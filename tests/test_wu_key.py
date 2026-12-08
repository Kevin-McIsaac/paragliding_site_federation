"""Key discovery: parse the page, precedence, rejection, and the secret rules.

No network anywhere in this file: the page fetch and the API transport are
fakes, and the clock is a fixed timestamp.
"""

import json
import urllib.error
from pathlib import Path

import pytest

from src.wu_key import (
    KeyDiscoveryError,
    mask,
    parse_key,
    resolve_key,
)

FIXTURES = Path(__file__).parent / "fixtures"
PAGE = (FIXTURES / "wundermap_with_key.html").read_text(encoding="utf-8")
PAGE_KEY = "0123456789abcdef0123456789abcdef"
NOW = 1_800_000_000.0
NOW_ISO = "2027-01-15T08:00:00Z"


class FakeApi:
    """Records every validation call; raises 401 for rejected keys."""

    def __init__(self, rejected=()):
        self.rejected = set(rejected)
        self.calls = []

    def __call__(self, url, params, api_key):
        self.calls.append(api_key)
        if api_key in self.rejected:
            raise urllib.error.HTTPError(url, 401, "Unauthorized", None, None)
        return {"location": {"stationId": []}}


def page(text=PAGE):
    calls = []

    def fetch(url):
        calls.append(url)
        return text

    fetch.calls = calls
    return fetch


def write_cache(path: Path, key: str, discovered_utc: str = NOW_ISO) -> None:
    path.write_text(
        json.dumps(
            {
                "key": key,
                "source": "page",
                "discovered_utc": discovered_utc,
                "validated_utc": discovered_utc,
            }
        ),
        encoding="utf-8",
    )


def resolve(tmp_path, *, env=None, cached_utc=None, text=PAGE, rejected=(), force=False):
    cache_path = tmp_path / "wu_api_key.json"
    if cached_utc is not None:
        write_cache(cache_path, "cachedkeycachedkeycachedkey00001", cached_utc)
    api = FakeApi(rejected=rejected)
    fetch = page(text)
    found = resolve_key(
        page_fetch=fetch,
        api_transport=api,
        cache_path=cache_path,
        env=env or {},
        now=lambda: NOW,
        force=force,
        log=lambda _message: None,
    )
    return found, api, fetch, cache_path


def test_parse_key_from_the_page_config():
    assert parse_key(PAGE) == PAGE_KEY
    assert parse_key("<html>no key here</html>") is None


def test_mask_never_exposes_the_key():
    assert mask(PAGE_KEY) == "****cdef"
    assert PAGE_KEY not in mask(PAGE_KEY)


def test_environment_key_wins_and_is_not_written_to_the_cache(tmp_path):
    env_key = "envkeyenvkeyenvkeyenvkeyenvkey000"
    found, api, fetch, cache_path = resolve(tmp_path, env={"WUNDERGROUND_API_KEY": env_key})
    assert found.key == env_key
    assert found.source == "env"
    assert fetch.calls == []
    assert not cache_path.exists()


def test_fresh_cache_key_is_used_before_the_page(tmp_path):
    key = "cachedkeycachedkeycachedkey00001"
    found, api, fetch, _cache = resolve(tmp_path, cached_utc=NOW_ISO)
    assert found.key == key
    assert found.source == "cache"
    assert fetch.calls == []


def test_stale_cache_key_rediscovered_from_the_page(tmp_path):
    found, api, fetch, cache_path = resolve(tmp_path, cached_utc="2020-01-01T00:00:00Z")
    assert found.key == PAGE_KEY
    assert found.source == "page"
    assert fetch.calls
    # The page key is persisted for the next run.
    assert json.loads(cache_path.read_text())["key"] == PAGE_KEY


def test_rejected_environment_key_falls_through_to_the_page(tmp_path):
    found, api, fetch, _cache = resolve(
        tmp_path,
        env={"WUNDERGROUND_API_KEY": "deadkeydeadkeydeadkeydeadkeydead01"},
        rejected={"deadkeydeadkeydeadkeydeadkeydead01"},
    )
    assert found.key == PAGE_KEY
    assert found.source == "page"


def test_rejected_cache_key_falls_through_to_the_page(tmp_path):
    cached = "cachedkeycachedkeycachedkey00001"
    found, _api, _fetch, _cache = resolve(
        tmp_path, cached_utc=NOW_ISO, rejected={cached}
    )
    assert found.key == PAGE_KEY


def test_rejected_page_key_fails_closed(tmp_path):
    with pytest.raises(KeyDiscoveryError):
        resolve(tmp_path, rejected={PAGE_KEY})


def test_page_without_the_key_field_fails_closed(tmp_path):
    with pytest.raises(KeyDiscoveryError):
        resolve(tmp_path, text="<html>changed</html>")


def test_page_fetch_failure_fails_closed(tmp_path):
    def broken(_url):
        raise OSError("network down")

    with pytest.raises(KeyDiscoveryError):
        resolve_key(
            page_fetch=broken,
            api_transport=FakeApi(),
            cache_path=tmp_path / "k.json",
            env={},
            now=lambda: NOW,
        )


def test_force_skips_environment_and_cache(tmp_path):
    env_key = "envkeyenvkeyenvkeyenvkeyenvkey000"
    found, _api, fetch, _cache = resolve(
        tmp_path,
        env={"WUNDERGROUND_API_KEY": env_key},
        cached_utc=NOW_ISO,
        force=True,
    )
    assert found.key == PAGE_KEY
    assert found.source == "page"
    assert fetch.calls
