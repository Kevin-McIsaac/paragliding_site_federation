"""Match launches to nearby Weather Underground PWS stations.

The site catalog answers "where can I launch". This answers "what is the wind
doing there right now", by giving each launch the id of its nearest WU personal
weather station (PWS) - a thing the site itself does not carry.

The economics that shape the whole module: the only WU call that costs quota is
discovery (``v3/location/near``, 1500/day and 30/minute per key, shared with
the app's live map layer). That one response already carries every station's
coordinates, QC status and last-update time - so the 200 m matching, the tier
assignment and the liveness flags are all *free* offline work against a
persistent station cache. The probe phase therefore spends a call only where
the cache cannot answer, checkpoints the cache after every probe so an
interrupted run resumes instead of re-probing, and re-runs cost ~zero.

Match rule (decided 2026-09): nearest station first; ``on-site`` tier within
ON_SITE_RADIUS_M, ``nearby`` tier within NEARBY_RADIUS_M, nothing beyond. A
cache hit inside NEARBY_RADIUS_M is accepted without probing - it is the
nearest station among the ones discovered, which is the rule that was agreed,
not a proof of global nearestness.
"""

from __future__ import annotations

import csv
import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path

from src.matcher import haversine_m

#: Tier 1 - a station this close is treated as the launch's own weather.
ON_SITE_RADIUS_M = 200.0

#: Tier 2 - usable context, but flagged, because a station 2 km away and
#: downhill does not describe the wind on the hill.
NEARBY_RADIUS_M = 2000.0

#: The catalogue radius: every station the discovery endpoint returns within
#: this distance of a site. Deliberately wider than the tier-2 match, because
#: the catalogue is map data, while the published CSV carries one station.
CATALOGUE_RADIUS_M = 5000.0

#: ``v3/location/near`` answers with at most this many stations. A full answer
#: whose farthest hit is still inside the catalogue radius may have been cut
#: short - the site is flagged ``truncated`` rather than promised complete.
NEAR_HIT_LIMIT = 10

NEAR_URL = "https://api.weather.com/v3/location/near"
DASHBOARD_URL_TEMPLATE = "https://www.wunderground.com/dashboard/pws/{station_id}"
OBS_SOURCE = WU_PWS = "wu-pws"

#: A geocode whose discovery probe found no stations. An empty answer covers
#: nearby points too (see Cache.empty_probes).
EMPTY_PROBE_RADIUS_M = 2000.0

#: Every probe point is remembered. A repeat probe at the same point returns
#: the same ten stations and spends quota for nothing; 500 m is small enough
#: that a genuinely different launch still gets its own probe.
PROBE_REUSE_RADIUS_M = 500.0

#: ~17 calls/minute against a 30/minute limit the app's map layer shares.
MIN_PROBE_INTERVAL_S = 3.5

CACHE_PATH = Path("state/pws_station_cache.json")
OUTPUT_PATH = Path("app/site_weather_stations.csv")
SITES_PATH = Path("app/sites.csv")

OUTPUT_FIELDS = [
    "site_ref",
    "site_name",
    "site_lat",
    "site_lon",
    "site_alt",
    "obs_source",
    "obs_station_id",
    "obs_station_url",
    "obs_station_distance_m",
    "obs_station_tier",
    "obs_station_qc",
    "obs_station_last_obs_epoch",  # the API's updateTimeUtc: seconds, not ISO
    "generated_utc",
]


@dataclass
class Station:
    station_id: str
    lat: float
    lon: float
    qc_status: int | None = None
    update_time_utc: str | None = None  # epoch seconds, per network's cadence
    network: str = WU_PWS
    elevation: float | None = None  # metres ASL (BOM supplies it; WU would need a call)
    url: str | None = None  # network-specific station page, set by the adapter


def cache_key(station: Station) -> str:
    """Namespaced by network: a WU id and a BOM WMO number can never collide,
    and the same numeric id on two networks is two different stations."""
    return f"{station.network}:{station.station_id}"


#: How stale a station may be and still count as "alive" for nearest-alive
#: matching. Per network, because cadence differs: WU PWS report every few
#: minutes (24 h of silence means dead), BOM files refresh every 10 min
#: (40 min means the station or the state file stopped), Holfuy every ~10 min
#: (same 40 min), METAR hourly (when added). A station with no timestamp at
#: all is treated as alive - liveness is a bonus signal, not a gate, and the
#: epoch column exposes what we know.
NETWORK_TTL_S = {"wu-pws": 24 * 3600, "bom": 40 * 60, "holfuy": 40 * 60}

#: Networks whose stations enter the match pool only when asked for by name.
#: ``Cache.nearest`` is source-blind, so nothing about a station's own fields
#: can keep it out of a result - the pool is the only gate, and it has to be a
#: deliberate one. Holfuy is here because its catalogue is Holfuy's
#: compilation and its rows may not ship until licensing is on file: a cached
#: Holfuy station must not quietly win a match on a default run and land in
#: app/site_weather_stations.csv. See the README's licensing note.
OPT_IN_NETWORKS = frozenset({"holfuy"})


def is_alive(station: Station, now: float | None) -> bool:
    if now is None or station.update_time_utc is None:
        return True
    try:
        seen = float(station.update_time_utc)
    except (TypeError, ValueError):
        return True
    return (now - seen) <= NETWORK_TTL_S.get(station.network, 24 * 3600)


@dataclass
class Cache:
    """Every station a discovery probe has ever returned, keyed by id.

    Written back after *each* probe: the file is the run's checkpoint, so
    killing the batch midway costs nothing but the probe in flight.
    """

    path: Path
    stations: dict[str, Station] = field(default_factory=dict)
    #: Geocodes whose probe came back with no stations at all. The endpoint
    #: answers a stationless area with HTTP 404, which is an *answer*, not an
    #: error - recording the point is what keeps a re-run from re-probing it
    #: forever. Coverage is conservative (EMPTY_PROBE_RADIUS_M): if the
    #: endpoint's search radius turns out smaller than our tier-2 radius, a
    #: later run simply probes again.
    empty_probes: list[tuple[float, float]] = field(default_factory=list)
    #: Every geocode ever probed, with or without stations. Without this a
    #: site whose nearest station is 2-5 km away (inside the catalogue radius,
    #: outside the coverage radius) is probed again on every run: the AU build
    #: re-spent 311 probes that way.
    probed_points: list[tuple[float, float]] = field(default_factory=list)

    @classmethod
    def load(cls, path: Path) -> "Cache":
        cache = cls(path=path)
        if path.exists():
            raw = json.loads(path.read_text(encoding="utf-8"))
            for key, s in raw.get("stations", {}).items():
                # Migration: entries written before multi-network support have
                # no network field and bare WU ids as keys.
                if "network" not in s:
                    s["network"] = WU_PWS
                station = Station(**s)
                cache.stations[cache_key(station)] = station
            cache.empty_probes = [tuple(p) for p in raw.get("empty_probes", [])]
            cache.probed_points = [tuple(p) for p in raw.get("probed_points", [])]
        return cache

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "stations": {
                key: {
                    "station_id": s.station_id,
                    "lat": s.lat,
                    "lon": s.lon,
                    "qc_status": s.qc_status,
                    "update_time_utc": s.update_time_utc,
                    "network": s.network,
                    "elevation": s.elevation,
                    "url": s.url,
                }
                for key, s in self.stations.items()
            },
            "empty_probes": [[lat, lon] for lat, lon in self.empty_probes],
            "probed_points": [[lat, lon] for lat, lon in self.probed_points],
        }
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=1), encoding="utf-8")
        tmp.replace(self.path)

    def merge(self, stations: list[Station]) -> int:
        """Add stations not already cached; freshness always wins."""
        fresh = 0
        for s in stations:
            old = self.stations.get(cache_key(s))
            if old is None or s.update_time_utc != old.update_time_utc:
                fresh += 1
            self.stations[cache_key(s)] = s
        return fresh

    def nearest(
        self,
        lat: float,
        lon: float,
        now: float | None = None,
        pool: frozenset[str] | set[str] | None = None,
    ) -> tuple[Station, float] | None:
        """Nearest station that is alive; nearest dead one as fallback.

        Source-blind *within the pool*: the network field records provenance,
        it never ranks. But it does gate - ``pool`` names the networks a caller
        is willing to take a station from, and the default ``None`` means every
        network. The pool is the only thing standing between a cached station
        and the published CSV, so callers that publish must pass one.

        A dead nearest station loses only to a *live* farther one - if nothing
        is alive, the dead nearest is still returned and flagged, because a
        dead station is a finding the output should carry."""
        nearest_alive: tuple[Station, float] | None = None
        nearest_any: tuple[Station, float] | None = None
        for s in self.stations.values():
            if pool is not None and s.network not in pool:
                continue
            d = haversine_m(lat, lon, s.lat, s.lon)
            if nearest_any is None or d < nearest_any[1]:
                nearest_any = (s, d)
            if is_alive(s, now) and (nearest_alive is None or d < nearest_alive[1]):
                nearest_alive = (s, d)
        return nearest_alive or nearest_any

    def mark_probed(self, lat: float, lon: float) -> None:
        self.probed_points.append((lat, lon))

    def was_probed(self, lat: float, lon: float) -> bool:
        """True when this point already got its own ten-nearest answer."""
        return any(
            haversine_m(lat, lon, p[0], p[1]) <= PROBE_REUSE_RADIUS_M
            for p in self.probed_points
        )

    def covered(
        self,
        lat: float,
        lon: float,
        pool: frozenset[str] | set[str] | None = None,
        radius_m: float = NEARBY_RADIUS_M,
    ) -> bool:
        """True when the cache can already answer for this point: the point
        was probed, a station is within ``radius_m``, or a probe came back
        empty nearby.

        ``pool`` must match what the caller will match against, or a station
        we are not allowed to use would suppress a probe we do want to spend.
        """
        if self.was_probed(lat, lon):
            return True
        hit = self.nearest(lat, lon, pool=pool)
        if hit is not None and hit[1] <= radius_m:
            return True
        return any(
            haversine_m(lat, lon, p[0], p[1]) <= EMPTY_PROBE_RADIUS_M
            for p in self.empty_probes
        )


@dataclass
class Site:
    ref: str
    name: str
    lat: float
    lon: float
    alt: str
    country: str = ""


def load_sites(
    sites_path: Path = SITES_PATH,
    prefixes: tuple[str, ...] | None = ("ansg:",),
    countries: frozenset[str] | None = None,
) -> list[Site]:
    """Catalog rows to enrich. ``prefixes`` selects guides by ref (``None``
    keeps every guide); when ``countries`` is given the ref prefixes must also
    match that country's rows - how PGE (worldwide) contributes just its
    Australian sites."""
    sites: list[Site] = []
    with open(sites_path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            ref = row.get("ref", "")
            if prefixes is not None and not any(ref.startswith(p) for p in prefixes):
                continue
            if countries is not None and row.get("country") not in countries:
                continue
            try:
                lat, lon = float(row["latitude"]), float(row["longitude"])
            except (TypeError, ValueError):
                continue  # no coordinates, no station match possible
            sites.append(
                Site(
                    ref=ref,
                    name=row.get("name", ""),
                    lat=lat,
                    lon=lon,
                    alt=row.get("altitude", ""),
                    country=row.get("country", ""),
                )
            )
    return sites


def load_ansg_sites(sites_path: Path = SITES_PATH) -> list[Site]:
    """The original scope: the Australian National Site Guide only."""
    return load_sites(sites_path, prefixes=("ansg:",))


def parse_near_response(payload: dict) -> list[Station]:
    """Pull the stations out of a v3/location/near response.

    The live endpoint returns *column-oriented* data - ``location`` holding
    parallel arrays (``stationId[]``, ``latitude[]``, ``longitude[]``,
    ``qcStatus[]`` (1 = QC passed, -1 = none), ``updateTimeUtc[]``) - which is
    not the list-of-objects shape the app's discovery doc describes. Both
    shapes are accepted here; the fixture is the real verified column shape.
    ``distanceKm`` is not kept - the haversine against our own launch
    coordinates is what the tiers use.
    """
    location = payload.get("location")
    if isinstance(location, dict) and isinstance(location.get("stationId"), list):
        # Column shape: zip the parallel arrays defensively over the shortest.
        ids = location["stationId"]
        lats = location.get("latitude") or []
        lons = location.get("longitude") or []
        qc = location.get("qcStatus") or []
        updated = location.get("updateTimeUtc") or []
        stations = []
        for i, station_id in enumerate(ids):
            if i >= len(lats) or i >= len(lons) or lats[i] is None or lons[i] is None:
                continue
            stations.append(
                Station(
                    station_id=str(station_id),
                    lat=float(lats[i]),
                    lon=float(lons[i]),
                    qc_status=qc[i] if i < len(qc) else None,
                    update_time_utc=updated[i] if i < len(updated) else None,
                )
            )
        return stations
    # Object shape: a list of station objects (documented, kept for tolerance).
    stations = []
    for hit in location if isinstance(location, list) else payload.get("stations") or []:
        station_id = hit.get("stationId")
        lat, lon = hit.get("latitude"), hit.get("longitude")
        if not station_id or lat is None or lon is None:
            continue
        stations.append(
            Station(
                station_id=str(station_id),
                lat=float(lat),
                lon=float(lon),
                qc_status=hit.get("qcStatus"),
                update_time_utc=hit.get("updateTimeUtc"),
            )
        )
    return stations


def probe(
    lat: float,
    lon: float,
    api_key: str,
    transport,
) -> list[Station]:
    """One discovery call, via an injectable transport (tests pass a fake)."""
    payload = transport(NEAR_URL, {"geocode": f"{lat},{lon}", "product": "pws", "format": "json"}, api_key)
    return parse_near_response(payload)


def throttle(clock) -> None:
    """Sleep to the shared-key rate budget. ``clock`` returns the current
    monotonic time, so tests can fast-forward without waiting."""
    state = getattr(throttle, "_last", None)
    now = clock()
    if state is not None:
        waited = now - state
        if waited < MIN_PROBE_INTERVAL_S:
            time.sleep(MIN_PROBE_INTERVAL_S - waited)
    throttle._last = clock()


@dataclass
class RunStats:
    probes: int = 0
    sites: int = 0
    needs_probe: int = 0
    matched_on_site: int = 0
    matched_nearby: int = 0
    unmatched: int = 0


def enrich(
    sites: list[Site],
    cache: Cache,
    api_key: str | None,
    transport,
    clock=time.monotonic,
    pool: frozenset[str] | set[str] | None = None,
) -> RunStats:
    """Probe where the cache is silent and a key is available, then match
    every site offline. Sites left unprobed are counted in ``needs_probe``
    and simply match against whatever the cache holds - probing and
    matching stay separable, so an offline run is still useful.

    ``pool`` is passed to both the probe decision and the match, so a station
    we are not allowed to publish never suppresses the probe that would have
    found one we are."""
    stats = RunStats(sites=len(sites))
    throttle._last = None  # a fresh run may probe immediately
    for site in sites:
        if cache.covered(site.lat, site.lon, pool=pool):
            continue
        if not api_key:
            stats.needs_probe += 1
            continue
        throttle(clock)
        found = probe(site.lat, site.lon, api_key, transport)
        if not found:
            cache.empty_probes.append((site.lat, site.lon))
        cache.mark_probed(site.lat, site.lon)
        cache.merge(found)
        cache.save()  # checkpoint: the next run resumes here
        stats.probes += 1
    for site in sites:
        hit = cache.nearest(site.lat, site.lon, pool=pool)
        if hit is None or hit[1] > NEARBY_RADIUS_M:
            stats.unmatched += 1
        elif hit[1] <= ON_SITE_RADIUS_M:
            stats.matched_on_site += 1
        else:
            stats.matched_nearby += 1
    return stats


def match_row(
    site: Site,
    cache: Cache,
    generated_utc: str,
    now: float | None = None,
    pool: frozenset[str] | set[str] | None = None,
) -> dict[str, str]:
    row = {field: "" for field in OUTPUT_FIELDS}
    hit = cache.nearest(site.lat, site.lon, now=now, pool=pool)
    row.update(
        site_ref=site.ref,
        site_name=site.name,
        site_lat=f"{site.lat:.6f}",
        site_lon=f"{site.lon:.6f}",
        site_alt=site.alt,
        obs_source=hit[0].network if hit else "",
        generated_utc=generated_utc,
    )
    if hit is not None and hit[1] <= NEARBY_RADIUS_M:
        station, distance = hit
        row.update(
            obs_station_id=station.station_id,
            obs_station_url=station.url or DASHBOARD_URL_TEMPLATE.format(station_id=station.station_id),
            obs_station_distance_m=f"{distance:.0f}",
            obs_station_tier="on-site" if distance <= ON_SITE_RADIUS_M else "nearby",
            obs_station_qc="" if station.qc_status is None else str(station.qc_status),
            obs_station_last_obs_epoch=station.update_time_utc if station.update_time_utc is not None else "",
        )
    return row


def write_output(
    sites: list[Site],
    cache: Cache,
    output_path: Path = OUTPUT_PATH,
    generated_utc: str = "",
    now: float | None = None,
    pool: frozenset[str] | set[str] | None = None,
) -> None:
    """Every site gets a row, matched or not - an absent station is a finding
    too, and the empty tier says so without a join back to sites.csv."""
    import io

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f, lineterminator="\n")
        writer.writerow(OUTPUT_FIELDS)
        for site in sites:
            buffer = io.StringIO()
            csv.writer(buffer, lineterminator="").writerow(
                [
                    match_row(site, cache, generated_utc, now, pool=pool)[k]
                    for k in OUTPUT_FIELDS
                ]
            )
            f.write(buffer.getvalue() + "\n")


def match_pool(cache: Cache, networks: tuple[str, ...] | list[str]) -> set[str]:
    """The networks a run may take a station from.

    Every network already in the cache, plus the ones this run fetched -
    *minus* the opt-in networks that were not asked for by name. Historical
    behaviour is preserved deliberately: WU and BOM stations already cached
    stay in the pool whether or not this run fetched them, because that is
    what a run has always matched against. A network in ``OPT_IN_NETWORKS``
    (Holfuy) has no such standing - it enters only when named, because its
    rows may not ship yet.
    """
    pool = {s.network for s in cache.stations.values()} | set(networks)
    pool -= {n for n in OPT_IN_NETWORKS if n not in networks}
    return pool


def run(
    transport,
    api_key: str | None = None,
    cache_path: Path = CACHE_PATH,
    output_path: Path = OUTPUT_PATH,
    sites_path: Path = SITES_PATH,
    loader=load_ansg_sites,
    cache_only: bool = False,
    clock=time.monotonic,
    generated_utc: str = "",
    networks: tuple[str, ...] = (WU_PWS,),
    bom_fetcher=None,
) -> RunStats:
    sites = loader(sites_path)
    cache = Cache.load(cache_path)
    # Wall-clock epoch (not the throttle's monotonic clock): liveness is
    # judged against the station timestamps, which are real epochs.
    now = time.time()
    if "bom" in networks and not cache_only:
        from src.bom import refresh

        refresh(cache, bom_fetcher)
    pool = match_pool(cache, networks)
    if not cache_only and not api_key:
        needing = sum(1 for s in sites if not cache.covered(s.lat, s.lon, pool=pool))
        if needing:
            raise SystemExit(
                f"no working WU key could be discovered and the cache cannot "
                f"answer for {needing} site(s) - set WUNDERGROUND_API_KEY, "
                f"check the wundermap page, or use --cache-only to write the "
                f"partial match"
            )
    if cache_only:
        api_key = None
    stats = enrich(sites, cache, api_key, transport, clock, pool=pool)
    write_output(sites, cache, output_path, generated_utc, now, pool=pool)
    return stats


def tier_for(distance_m: float) -> str:
    """The published tier label for a station-to-site distance."""
    if distance_m <= ON_SITE_RADIUS_M:
        return "on-site"
    if distance_m <= NEARBY_RADIUS_M:
        return "nearby"
    return "extended"


def station_payload(station: Station) -> dict:
    """One station as the catalogue's ``stations`` entry."""
    return {
        "lat": station.lat,
        "lon": station.lon,
        "qc": station.qc_status,
        "last_obs_epoch": station.update_time_utc,
        "network": station.network,
        "url": station.url
        or DASHBOARD_URL_TEMPLATE.format(station_id=station.station_id),
    }


def build_catalogue(
    sites: list[Site],
    cache: Cache,
    country: str,
    radius_m: float = CATALOGUE_RADIUS_M,
    generated_utc: str = "",
    pool: frozenset[str] | set[str] | None = None,
) -> dict:
    """Every station within ``radius_m`` of each site in ``country``.

    The catalogue is a view of the cache: it spends no quota and adds no
    stations. A site with ten in-radius stations whose farthest is still inside
    the radius is flagged ``truncated`` - the endpoint's 10-nearest answer may
    have hidden more. A site with fewer than ten is complete within the radius.

    Output is deterministic: stations and sites are keyed and sorted, and the
    per-site station list is ordered by distance then id.
    """
    stations: dict[str, dict] = {}
    site_rows: dict[str, dict] = {}
    matched = 0
    truncated = 0
    for site in sites:
        hits = []
        for station in cache.stations.values():
            if pool is not None and station.network not in pool:
                continue
            distance = haversine_m(site.lat, site.lon, station.lat, station.lon)
            if distance <= radius_m:
                hits.append((station, distance))
        hits.sort(key=lambda pair: (pair[1], pair[0].station_id))
        links = [
            {
                "id": station.station_id,
                "distance_m": round(distance),
                "tier": tier_for(distance),
            }
            for station, distance in hits
        ]
        row = {
            "name": site.name,
            "lat": site.lat,
            "lon": site.lon,
            "alt": site.alt,
            "stations": links,
        }
        if links:
            matched += 1
        # Ten hits all inside the radius: the endpoint may have had more.
        if len(hits) >= NEAR_HIT_LIMIT and hits[-1][1] < radius_m:
            row["truncated"] = True
            truncated += 1
        site_rows[site.ref] = row
        for station, _distance in hits:
            stations.setdefault(station.station_id, station_payload(station))
    return {
        "country": country,
        "generated_utc": generated_utc,
        "radius_m": radius_m,
        "bbox": _catalogue_bbox(stations, sites),
        "stats": {
            "sites": len(sites),
            "matched": matched,
            "unmatched": len(sites) - matched,
            "truncated": truncated,
            "stations": len(stations),
        },
        "stations": dict(sorted(stations.items())),
        "sites": dict(sorted(site_rows.items())),
    }


#: Padding on the catalogue bbox, in degrees (~2 km). A viewport that touches
#: the edge of the data still asks for the country file that holds it.
BBOX_PAD_DEG = 0.02


def _catalogue_bbox(stations: dict[str, dict], sites: list[Site]) -> dict | None:
    """Where this catalogue's data lives, so an app can pick files by viewport.

    Prefers the stations, because those are the rows the app draws. Falls back
    to the sites when a country has no station at all.
    """
    points = [(row["lat"], row["lon"]) for row in stations.values()]
    if not points:
        points = [(site.lat, site.lon) for site in sites]
    if not points:
        return None
    lats = [lat for lat, _lon in points]
    lons = [lon for _lat, lon in points]
    return {
        "min_lat": round(min(lats) - BBOX_PAD_DEG, 4),
        "max_lat": round(max(lats) + BBOX_PAD_DEG, 4),
        "min_lon": round(min(lons) - BBOX_PAD_DEG, 4),
        "max_lon": round(max(lons) + BBOX_PAD_DEG, 4),
    }
