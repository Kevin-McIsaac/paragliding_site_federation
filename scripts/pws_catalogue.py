"""Build the per-country PWS catalogue: stations within 5 km of every launch.

The job is deliberately explicit and quota-aware:

1. discover a working WU key (environment, cache, or the wundermap page),
2. probe ``v3/location/near`` only for sites the cache cannot already answer,
3. write ``app/pws/<cc>.json`` and update ``app/pws/manifest.json``.

Usage (from the repo root):

    python -m scripts.pws_catalogue --country au
    python -m scripts.pws_catalogue --country au --dry-run
    python -m scripts.pws_catalogue --country au,de --max-probes 800
    python -m scripts.pws_catalogue --country au --cache-only

``--country`` is required and takes explicit ISO-2 codes. There is no default
and no ``--all``: spending quota is a deliberate act.

The run is resumable: the station cache is checkpointed after every probe, so
killing the job costs only the probe in flight. Re-running costs zero calls for
sites the cache already covers.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
import urllib.error
from datetime import datetime, timezone
from pathlib import Path

from src import pws
from src.pws import (
    CATALOGUE_RADIUS_M,
    WU_PWS,
    Cache,
    build_catalogue,
    load_sites,
    probe,
    throttle,
)
from src.wu_key import (
    KeyDiscoveryError,
    REJECTED_STATUSES,
    http_transport,
    resolve_key,
)

DEFAULT_OUTPUT_DIR = Path("app/pws")
MANIFEST_NAME = "manifest.json"

#: Leave headroom under the documented 1,500/day on the shared key.
DEFAULT_DAILY_CAP = 1200
DEFAULT_KEY_CACHE = Path("state/wu_api_key.json")
DEFAULT_BUDGET_PATH = Path("state/wu_probe_budget.json")


def parse_countries(raw: str) -> tuple[str, ...]:
    """``au,DE`` -> ``("au", "de")``. Rejects anything that is not ISO-2."""
    codes = []
    for part in raw.split(","):
        code = part.strip().lower()
        if not code:
            continue
        if len(code) != 2 or not code.isalpha():
            raise ValueError(f"'{part.strip()}' is not an ISO-2 country code")
        if code not in codes:
            codes.append(code)
    if not codes:
        raise ValueError("no country codes given")
    return tuple(codes)


def utc_today() -> str:
    """The UTC date. The probe budget and the API quota reset at UTC midnight."""
    return datetime.now(timezone.utc).date().isoformat()


def read_budget(path: Path, today: str) -> int:
    """Probes already spent today. A new day starts at zero."""
    if not path.exists():
        return 0
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    if raw.get("date") != today:
        return 0
    count = raw.get("probes", 0)
    return count if isinstance(count, int) and count > 0 else 0


def write_budget(path: Path, today: str, probes: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"date": today, "probes": probes}, indent=1), encoding="utf-8")
    tmp.replace(path)


def write_catalogue(output_dir: Path, country: str, payload: dict) -> dict:
    """Write one country file and return its manifest entry."""
    output_dir.mkdir(parents=True, exist_ok=True)
    body = json.dumps(payload, indent=1, sort_keys=True) + "\n"
    encoded = body.encode("utf-8")
    path = output_dir / f"{country}.json"
    path.write_bytes(encoded)
    return {
        "sites": payload["stats"]["sites"],
        "matched": payload["stats"]["matched"],
        "stations": payload["stats"]["stations"],
        "truncated": payload["stats"]["truncated"],
        "bbox": payload["bbox"],
        "generated_utc": payload["generated_utc"],
        "sha256": hashlib.sha256(encoded).hexdigest(),
        "bytes": len(encoded),
    }


def update_manifest(output_dir: Path, entries: dict[str, dict], generated_utc: str) -> Path:
    path = output_dir / MANIFEST_NAME
    manifest = {"generated_utc": generated_utc, "countries": {}}
    if path.exists():
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(existing.get("countries"), dict):
                manifest["countries"] = existing["countries"]
        except (OSError, ValueError):
            pass  # a corrupt manifest is rebuilt from the files we just wrote
    manifest["countries"].update(entries)
    manifest["generated_utc"] = generated_utc
    manifest["countries"] = dict(sorted(manifest["countries"].items()))
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(manifest, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)
    return path


def human_duration(seconds: float) -> str:
    if seconds < 90:
        return f"{seconds:.0f}s"
    return f"{seconds / 60:.0f}m"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--country",
        required=True,
        help="explicit ISO-2 code(s), comma separated: au or au,de. Required - "
        "there is no default and no --all",
    )
    parser.add_argument("--sites", type=Path, default=pws.SITES_PATH)
    parser.add_argument("--cache", type=Path, default=pws.CACHE_PATH)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--key-cache", type=Path, default=DEFAULT_KEY_CACHE)
    parser.add_argument("--budget", type=Path, default=DEFAULT_BUDGET_PATH)
    parser.add_argument(
        "--radius-km", type=float, default=CATALOGUE_RADIUS_M / 1000.0,
        help="catalogue radius per site (default 5)",
    )
    parser.add_argument(
        "--coverage-km", type=float, default=pws.NEARBY_RADIUS_M / 1000.0,
        help="a cached station this close means the site needs no probe "
        "(default 2, the existing tier-2 radius)",
    )
    parser.add_argument(
        "--max-probes", type=int, default=DEFAULT_DAILY_CAP,
        help=f"probes this run (default {DEFAULT_DAILY_CAP})",
    )
    parser.add_argument(
        "--daily-cap", type=int, default=DEFAULT_DAILY_CAP,
        help=f"probes per UTC day across runs (default {DEFAULT_DAILY_CAP})",
    )
    parser.add_argument(
        "--pace", type=float, default=pws.MIN_PROBE_INTERVAL_S,
        help=f"seconds between probes (default {pws.MIN_PROBE_INTERVAL_S})",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="report probes and time, spend nothing, write nothing",
    )
    parser.add_argument(
        "--cache-only", action="store_true",
        help="build from the cache; never probe and never need a key",
    )
    args = parser.parse_args(argv)

    try:
        countries = parse_countries(args.country)
    except ValueError as error:
        parser.error(str(error))

    today = utc_today()
    generated = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    try:
        all_sites = load_sites(args.sites, prefixes=None)
    except OSError as error:
        print(f"cannot read sites: {error}", file=sys.stderr)
        return 2

    available = {site.country for site in all_sites}
    missing = [code for code in countries if code not in available]
    if missing:
        known = ", ".join(sorted(code for code in available if code))
        parser.error(
            f"no sites for {', '.join(missing)} in {args.sites} (known: {known})"
        )

    sites = [site for site in all_sites if site.country in countries]
    cache = Cache.load(args.cache)
    # The catalogue is WU only: the pool gates who may appear, and a cached
    # Holfuy or BOM station must not fill a WU catalogue row.
    pool = frozenset({WU_PWS})
    coverage_m = args.coverage_km * 1000.0
    needing = [
        site for site in sites
        if not cache.covered(site.lat, site.lon, pool=pool, radius_m=coverage_m)
    ]

    if args.dry_run:
        print(
            f"{len(sites)} sites in {','.join(countries)}: "
            f"{len(needing)} need a probe, {len(sites) - len(needing)} cache-covered; "
            f"about {human_duration(len(needing) * args.pace)} at {args.pace}s each"
        )
        return 0

    used_today = read_budget(args.budget, today)
    remaining = max(0, args.daily_cap - used_today)
    budget = min(args.max_probes, remaining)
    if needing and not args.cache_only:
        if budget <= 0:
            print(
                f"daily probe budget spent ({used_today}/{args.daily_cap}); "
                f"{len(needing)} site(s) still need a probe - rerun tomorrow",
                file=sys.stderr,
            )
            return 3
        print(
            f"{len(sites)} sites in {','.join(countries)}: {len(needing)} need a "
            f"probe, budget {budget} (used {used_today}/{args.daily_cap} today)"
        )
    elif args.cache_only:
        print(
            f"{len(sites)} sites in {','.join(countries)}: cache-only, "
            f"{len(needing)} site(s) have no cached answer"
        )
    else:
        print(f"{len(sites)} sites in {','.join(countries)}: cache answers all")

    key = None
    if needing and not args.cache_only:
        try:
            key = resolve_key(cache_path=args.key_cache, log=print)
        except KeyDiscoveryError as error:
            print(f"[wu-key] {error}", file=sys.stderr)
            print("nothing probed and nothing written", file=sys.stderr)
            return 2
        # The validation call is a real call against the shared quota.
        used_today += 1
        write_budget(args.budget, today, used_today)
        budget = min(budget, max(0, args.daily_cap - used_today))

    pws.MIN_PROBE_INTERVAL_S = args.pace
    probes = 0
    to_probe = [] if args.cache_only else needing[:budget]
    for site in to_probe:
        throttle(time.monotonic)
        try:
            found = probe(site.lat, site.lon, key.key, http_transport)
        except urllib.error.HTTPError as error:
            if error.code in REJECTED_STATUSES:
                print("[wu-key] key rejected mid-run; rediscovering once", file=sys.stderr)
                try:
                    key = resolve_key(cache_path=args.key_cache, force=True, log=print)
                except KeyDiscoveryError as discovery_error:
                    print(f"[wu-key] {discovery_error}", file=sys.stderr)
                    break
                found = probe(site.lat, site.lon, key.key, http_transport)
            else:
                raise
        if not found:
            cache.empty_probes.append((site.lat, site.lon))
        cache.mark_probed(site.lat, site.lon)
        cache.merge(found)
        cache.save()  # checkpoint: an interrupted run resumes here
        probes += 1
        used_today += 1
        write_budget(args.budget, today, used_today)

    remaining_after = len(needing) - probes
    entries = {}
    for country in countries:
        country_sites = [site for site in sites if site.country == country]
        payload = build_catalogue(
            country_sites,
            cache,
            country,
            radius_m=args.radius_km * 1000.0,
            generated_utc=generated,
            pool=pool,
        )
        entry = write_catalogue(args.output_dir, country, payload)
        entries[country] = entry
        print(
            f"[{country}] {entry['sites']} sites, {entry['matched']} matched, "
            f"{entry['stations']} stations, {entry['truncated']} truncated -> "
            f"{args.output_dir / (country + '.json')}"
        )
    manifest = update_manifest(args.output_dir, entries, generated)

    print(
        f"{probes} probe(s) this run, {used_today}/{args.daily_cap} today; "
        f"{remaining_after} site(s) still unprobed; manifest {manifest}"
    )
    return 0 if remaining_after == 0 else 4


if __name__ == "__main__":
    sys.exit(main())
