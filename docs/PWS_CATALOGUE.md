# PWS catalogue: per-country build

`scripts/pws_catalogue.py` builds a catalogue of Weather Underground personal
weather stations (PWS) around every launch in a country. It discovers the
current API key at run time, probes the discovery API once per uncovered site,
and writes one JSON file per country.

The published nearest-station CSV (`app/site_weather_stations.csv`) is a
different job: it carries one station per site. This catalogue carries every
station within 5 km, for map display.

## Run

```bash
python -m scripts.pws_catalogue --country au
python -m scripts.pws_catalogue --country au --dry-run
python -m scripts.pws_catalogue --country au,de --max-probes 800
python -m scripts.pws_catalogue --country au --cache-only
```

`--country` is required and takes explicit ISO-2 codes. There is no default and
no `--all`, so quota is spent on purpose.

| Flag | Default | Meaning |
|---|---|---|
| `--radius-km` | 5 | catalogue radius per site |
| `--coverage-km` | 2 | cached station this close means no probe |
| `--max-probes` | 1200 | probes this run |
| `--daily-cap` | 1200 | probes per UTC day across runs |
| `--pace` | 3.5 | seconds between probes |
| `--cache-only` | off | build from the cache, no key |
| `--dry-run` | off | count probes and time, write nothing |

A run that cannot probe every uncovered site exits **4** after writing the
partial catalogue and a resume hint. A spent daily budget exits **3**. A failed
key discovery exits **2** and writes nothing.

## Key discovery

`src/wu_key.py` finds a working key, in this order:

1. `WUNDERGROUND_API_KEY` in the environment,
2. a cached key under 24 hours old,
3. the key embedded in the wundermap page config.

The page key is the website's own, not ours. It can rotate without notice, so
the run fails closed rather than publishing a broken catalogue. On 401 or 403
the key is discarded and rediscovered once.

The key is a secret:

- `state/wu_api_key.json` is gitignored (`state/` is committed by the weekly
  sync),
- logs show only the last four characters.

## Output

```
app/pws/au.json
app/pws/manifest.json
```

`au.json` holds every station within the radius, plus the site-to-station links:

```json
{
  "country": "au",
  "radius_m": 5000,
  "stats": {"sites": 610, "matched": 480, "unmatched": 130,
            "truncated": 3, "stations": 812},
  "stations": {
    "IBURGE35": {"lat": -31.853339, "lon": 116.762605, "qc": 1,
                 "last_obs_epoch": "1796855658", "network": "wu-pws", "url": "..."}
  },
  "sites": {
    "ansg:123": {"name": "Mt Bakewell", "lat": -31.853, "lon": 116.765,
                 "alt": "256",
                 "stations": [{"id": "IBURGE35", "distance_m": 230,
                               "tier": "on-site"}]}
  }
}
```

Tiers: `on-site` ≤200 m, `nearby` ≤2 km, `extended` ≤5 km.

`truncated: true` on a site means it had ten in-radius stations and the
farthest was still inside the radius. The endpoint answers with the ten nearest,
so more may exist. The flag is honest about that rather than promising complete
coverage.

## Quota

The documented free entitlement is 1,500 calls/day and 30/minute, shared with
the app's live map layer. The defaults stay under both: 3.5 s between probes,
1,200/day, and a validation call counted in the budget.

The budget day is the UTC date, so the cap resets at 08:00 Perth.

The station cache (`state/pws_station_cache.json`) is checkpointed after every
probe. Killing a run costs only the probe in flight, and a re-run spends nothing
on sites the cache already covers.

## Tests

```bash
.venv/bin/python -m pytest tests/test_wu_key.py tests/test_pws_catalogue.py -q
```

No network: the page fetch and the API transport are fakes.
