"""Discover the Weather Underground discovery key used by ``v3/location/near``.

The documented PWS entitlement is per user, but the public wundermap page embeds
the website's own key in its page config. This module reads that key at run
time, validates it with one call, and caches it for a day.

The key is a secret:

- the cache file is gitignored (``state/`` is committed by the weekly sync),
- the key is never logged, only its last four characters.

Precedence, first hit wins:

1. ``WUNDERGROUND_API_KEY`` in the environment (a real user key),
2. the cached key, while it is under the TTL,
3. the wundermap page.

A rejected key (HTTP 401/403) is discarded and the next source is tried once.
Discovery fails closed: a run that cannot obtain a working key must not spend
probes or publish a catalogue.

Verified live on 2026-12-09: the page key returned HTTP 200 from
``v3/location/near`` at the Mt Bakewell reference point.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Mapping

USER_AGENT = "paragliding-site-federation/1.0"

WUNDERMAP_URL = "https://www.wunderground.com/wundermap?weather-stations=temperature-wind"
NEAR_URL = "https://api.weather.com/v3/location/near"

#: The page config carries the key as ``"API_KEY":"<32 hex>"``.
KEY_PATTERN = re.compile(r'"API_KEY"\s*:\s*"([0-9a-fA-F]{32})"')

#: A station-dense point, used only to prove the key works.
VALIDATION_POINT = (-31.853, 116.765)  # Mt Bakewell, WA

DEFAULT_CACHE_PATH = Path("state/wu_api_key.json")

#: The site rotates keys without notice. Re-read the page once a day.
TTL_S = 24 * 3600

REJECTED_STATUSES = frozenset({401, 403})


class KeyDiscoveryError(RuntimeError):
    """No working key could be found from any source."""


@dataclass(frozen=True)
class WuKey:
    key: str
    source: str  # "env" | "cache" | "page"
    discovered_utc: str


def parse_key(page: str) -> str | None:
    """Return the 32-character API key embedded in a wundermap page, or None."""
    match = KEY_PATTERN.search(page)
    return match.group(1) if match else None


def mask(key: str) -> str:
    """A log-safe label. Never write the key itself to a log or a report."""
    return f"****{key[-4:]}" if len(key) >= 4 else "****"


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_utc(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc
        ).timestamp()
    except ValueError:
        return None


def http_page_fetch(url: str, timeout: float = 30.0) -> str:
    """Fetch a public page as text. Thin on purpose; tests inject their own."""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read().decode("utf-8", "replace")


def http_transport(url: str, params: dict, api_key: str) -> dict:
    """The real JSON transport for ``v3/location/near``.

    HTTP 404 means the geocode has no stations in range - an answer, not an
    error - so it comes back as an empty response. 429 is the shared key's
    rate or quota signal: back off past the 30/minute window and retry, then
    fail loudly.
    """
    params = {**params, "apiKey": api_key}
    full_url = f"{url}?{urllib.parse.urlencode(params)}"
    for attempt in range(3):
        try:
            with urllib.request.urlopen(full_url, timeout=30) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return {"location": {"stationId": []}}
            if error.code == 429 and attempt < 2:
                time.sleep(60 * (attempt + 1))
                continue
            raise
    raise RuntimeError(f"giving up on {url} after repeated 429s")


def validate_key(
    key: str,
    api_transport: Callable[[str, dict, str], dict] = http_transport,
    geocode: tuple[float, float] = VALIDATION_POINT,
) -> bool:
    """One discovery call. True when the key is accepted.

    Raises for failures that are not a rejected key (network, 5xx), because a
    transient error must not discard a working key.
    """
    try:
        api_transport(
            NEAR_URL,
            {"geocode": f"{geocode[0]},{geocode[1]}", "product": "pws", "format": "json"},
            key,
        )
        return True
    except urllib.error.HTTPError as error:
        if error.code in REJECTED_STATUSES:
            return False
        raise


def _load_cache(path: Path) -> dict | None:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None  # a corrupt cache is not a key; rediscover instead


def _save_cache(path: Path, entry: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(entry, indent=1), encoding="utf-8")
    tmp.replace(path)


def resolve_key(
    page_fetch: Callable[[str], str] = http_page_fetch,
    api_transport: Callable[[str, dict, str], dict] = http_transport,
    cache_path: Path = DEFAULT_CACHE_PATH,
    env: Mapping[str, str] | None = None,
    now: Callable[[], float] = time.time,
    ttl_s: int = TTL_S,
    force: bool = False,
    log: Callable[[str], None] | None = None,
) -> WuKey:
    """Find a working key, in precedence order. Raises KeyDiscoveryError.

    ``force`` skips the environment and the cache and reads the page. The run
    uses it after a 401: the key we held is dead, so holding it again is a
    wasted call.
    """
    env = os.environ if env is None else env
    log = (lambda message: None) if log is None else log

    def accepted(key: str, source: str, discovered: str | None = None) -> WuKey:
        if not validate_key(key, api_transport):
            raise _Rejected(f"{source} key {mask(key)} was rejected")
        stamp = discovered or _utc_now()
        return WuKey(key=key, source=source, discovered_utc=stamp)

    # 1. an explicitly configured key always wins.
    env_key = "" if force else env.get("WUNDERGROUND_API_KEY", "").strip()
    if env_key:
        try:
            found = accepted(env_key, "env")
        except _Rejected as rejection:
            log(f"[wu-key] {rejection}; falling back to discovery")
        else:
            log(f"[wu-key] source=env {mask(env_key)}")
            return found

    # 2. a cached key, while fresh.
    cached = None if force else _load_cache(cache_path)
    cached_key = (cached or {}).get("key", "")
    if cached_key and _is_fresh(cached, now(), ttl_s):
        try:
            found = accepted(cached_key, "cache", cached.get("discovered_utc"))
        except _Rejected as rejection:
            log(f"[wu-key] {rejection}; rediscovering")
        else:
            log(f"[wu-key] source=cache {mask(cached_key)}")
            return found

    # 3. the wundermap page.
    try:
        page = page_fetch(WUNDERMAP_URL)
    except Exception as error:  # noqa: BLE001 - any fetch failure is the same answer
        raise KeyDiscoveryError(f"could not read the wundermap page: {error}") from error
    scraped = parse_key(page)
    if not scraped:
        raise KeyDiscoveryError(
            "the wundermap page carried no API_KEY field - the page format "
            "probably changed"
        )
    try:
        found = accepted(scraped, "page")
    except _Rejected as rejection:
        raise KeyDiscoveryError(
            f"{rejection}; the page key format is understood but the API says no"
        ) from None

    _save_cache(
        cache_path,
        {
            "key": found.key,
            "source": found.source,
            "discovered_utc": found.discovered_utc,
            "validated_utc": _utc_now(),
        },
    )
    log(f"[wu-key] source=page {mask(found.key)}")
    return found


class _Rejected(Exception):
    """Internal: this source's key did not validate."""


def _is_fresh(entry: dict | None, now: float, ttl_s: int) -> bool:
    if not entry:
        return False
    discovered = _parse_utc(entry.get("discovered_utc"))
    return discovered is not None and (now - discovered) < ttl_s
