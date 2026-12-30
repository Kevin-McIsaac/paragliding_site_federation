"""The per-country catalogue: radius, tiers, truncation, determinism, CLI."""

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from src.pws import (
    CATALOGUE_RADIUS_M,
    ON_SITE_RADIUS_M,
    Cache,
    Site,
    Station,
    build_catalogue,
    load_sites,
)
from scripts.pws_catalogue import parse_countries
from scripts import pws_catalogue

FIXTURES = Path(__file__).parent / "fixtures"
SITES = FIXTURES / "pws_sites.csv"

# ~1.113 m per 0.00001 degrees of latitude.
def lat_offset(metres: float) -> float:
    return metres / 111_320.0


def station(station_id: str, metres_from: float, base=(-31.853, 116.765)) -> Station:
    return Station(
        station_id=station_id,
        lat=base[0] + lat_offset(metres_from),
        lon=base[1],
        qc_status=1,
        update_time_utc="1796855658",
    )


def cache_with(*stations) -> Cache:
    cache = Cache(path=Path("/tmp/unused.json"))
    cache.merge(list(stations))
    return cache


def catalogue_for(*stations, radius_m=CATALOGUE_RADIUS_M) -> dict:
    site = Site("ansg:1", "Mt Bakewell", -31.853, 116.765, "256", "au")
    return build_catalogue(
        [site], cache_with(*stations), "au", radius_m=radius_m, generated_utc="2026-12-09T00:00:00Z"
    )


def test_stations_within_the_radius_are_listed_sorted_with_tiers():
    payload = catalogue_for(
        station("far", 3_300),
        station("near", 60),
        station("beyond", 6_700),
    )
    links = payload["sites"]["ansg:1"]["stations"]
    assert [link["id"] for link in links] == ["near", "far"]
    assert links[0]["tier"] == "on-site"  # <= 200 m
    assert links[1]["tier"] == "extended"  # 200 m .. 5 km
    assert payload["stats"]["stations"] == 2
    assert payload["stats"]["matched"] == 1
    assert "beyond" not in payload["stations"]


def test_site_with_no_station_is_kept_as_a_finding():
    payload = catalogue_for()
    row = payload["sites"]["ansg:1"]
    assert row["stations"] == []
    assert payload["stats"]["unmatched"] == 1


def test_ten_hits_all_inside_the_radius_are_flagged_truncated():
    stations = [station(f"s{i}", 100 * (i + 1)) for i in range(10)]
    payload = catalogue_for(*stations)
    assert len(payload["sites"]["ansg:1"]["stations"]) == 10
    assert payload["sites"]["ansg:1"]["truncated"] is True
    assert payload["stats"]["truncated"] == 1


def test_nine_hits_are_not_truncated():
    stations = [station(f"s{i}", 100 * (i + 1)) for i in range(9)]
    payload = catalogue_for(*stations)
    assert "truncated" not in payload["sites"]["ansg:1"]


def test_ten_hits_with_the_last_outside_the_radius_are_not_truncated():
    stations = [station(f"s{i}", 400 * (i + 1)) for i in range(9)]
    stations.append(station("outside", 5_400))
    payload = catalogue_for(*stations)
    links = payload["sites"]["ansg:1"]["stations"]
    assert len(links) == 9
    assert "truncated" not in payload["sites"]["ansg:1"]


def test_output_is_deterministic():
    stations = [station(f"s{i}", 100 * (i + 1)) for i in range(9)]
    first = catalogue_for(*stations)
    second = catalogue_for(*reversed(stations))
    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)


def test_pool_gates_which_networks_appear():
    wu = station("wu1", 100)
    bom = Station(station_id="bom1", lat=-31.8531, lon=116.765, network="bom")
    payload = build_catalogue(
        [Site("ansg:1", "Mt Bakewell", -31.853, 116.765, "256", "au")],
        cache_with(wu, bom),
        "au",
        pool=frozenset({"wu-pws"}),
    )
    assert list(payload["stations"]) == ["wu1"]


def test_tier_boundaries_match_the_published_tiers():
    payload = catalogue_for(
        station("on-site", 190),
        station("nearby", 1_990),
        station("extended", 2_100),
    )
    tiers = {link["id"]: link["tier"] for link in payload["sites"]["ansg:1"]["stations"]}
    assert tiers["on-site"] == "on-site"
    assert tiers["nearby"] == "nearby"
    assert tiers["extended"] == "extended"


def test_load_sites_keeps_the_country_and_can_skip_prefix_filtering():
    sites = load_sites(SITES, prefixes=None)
    assert [site.country for site in sites] == ["au", "au", "ch"]
    assert [site.ref for site in sites] == ["ansg:1", "ansg:2", "ansg:3"]
    only_au = load_sites(SITES, prefixes=None, countries=frozenset({"au"}))
    assert len(only_au) == 2


def test_parse_countries_normalises_and_deduplicates():
    assert parse_countries("au, DE ,au") == ("au", "de")
    with pytest.raises(ValueError):
        parse_countries("aus")
    with pytest.raises(ValueError):
        parse_countries("a1")
    with pytest.raises(ValueError):
        parse_countries("  ")


def test_utc_today_follows_the_utc_clock(monkeypatch):
    """The budget date is UTC: Perth is already on the next date at 08:00."""

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            assert tz is timezone.utc
            return datetime(2026, 12, 9, 23, 30, tzinfo=timezone.utc)

    monkeypatch.setattr(pws_catalogue, "datetime", FrozenDateTime)
    assert pws_catalogue.utc_today() == "2026-12-09"


def test_cli_requires_country():
    with pytest.raises(SystemExit):
        pws_catalogue.main(["--dry-run", "--sites", str(SITES)])


def test_dry_run_reports_probes_without_writing(tmp_path, capsys):
    output_dir = tmp_path / "pws"
    code = pws_catalogue.main(
        [
            "--country", "au",
            "--sites", str(SITES),
            "--cache", str(tmp_path / "cache.json"),
            "--output-dir", str(output_dir),
            "--dry-run",
        ]
    )
    assert code == 0
    assert "2 sites in au" in capsys.readouterr().out
    assert not output_dir.exists()


def test_cache_only_writes_a_catalogue_without_a_key(tmp_path):
    output_dir = tmp_path / "pws"
    code = pws_catalogue.main(
        [
            "--country", "au",
            "--sites", str(SITES),
            "--cache", str(tmp_path / "cache.json"),
            "--output-dir", str(output_dir),
            "--key-cache", str(tmp_path / "key.json"),
            "--budget", str(tmp_path / "budget.json"),
            "--cache-only",
        ]
    )
    assert code in (0, 4)
    payload = json.loads((output_dir / "au.json").read_text())
    assert payload["country"] == "au"
    assert payload["stats"]["sites"] == 2
    manifest = json.loads((output_dir / "manifest.json").read_text())
    assert manifest["countries"]["au"]["sites"] == 2


def test_bbox_covers_every_station_with_padding():
    payload = catalogue_for(station("s1", 100), station("s2", 4_000))
    bbox = payload["bbox"]
    assert bbox is not None
    for row in payload["stations"].values():
        assert bbox["min_lat"] <= row["lat"] <= bbox["max_lat"]
        assert bbox["min_lon"] <= row["lon"] <= bbox["max_lon"]
    assert bbox["min_lat"] < bbox["max_lat"]
    assert bbox["min_lon"] < bbox["max_lon"]


def test_bbox_falls_back_to_the_sites_when_no_station_exists():
    payload = catalogue_for()
    bbox = payload["bbox"]
    site = payload["sites"]["ansg:1"]
    assert bbox["min_lat"] <= site["lat"] <= bbox["max_lat"]
    assert bbox["min_lon"] <= site["lon"] <= bbox["max_lon"]
