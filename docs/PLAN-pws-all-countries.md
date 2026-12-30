# Plan: PWS catalogue for every country

`scripts/pws_catalogue.py` builds one Weather Underground PWS catalogue per
country. This plan extends the run from Western Europe to every country in
`app/sites.csv`.

## Scope

- Every 2-letter country code in `app/sites.csv`: 134 codes, 18,749 sites.
- Australia (`au`) and Luxembourg (`lu`) are complete.
- The other 132 countries are partial or not started. Use `--dry-run` for the
  live count; do not trust a number written here.
- The 10 rows with a blank country and the 2 rows with country `c` are not
  valid ISO-2 codes. The script cannot take them, so they stay out.

## Quota

- Cap: 900 calls per UTC day. That is 1 validation call and up to 899 probes.
- Documented limit: 1,500 calls per day and 30 per minute.
- Pace: 3.5 s, about 17 calls per minute.
- The budget day is the UTC date. The cap resets at 08:00 Perth.
- A validation call counts against the cap.

## Estimate

- Sites left: 18,132 in 132 countries.
- Probes needed now: about 15,300. The first estimate was 16,521.
- A probe that finds stations also covers nearby launch sites, so the count
  falls every day.
- Runs at up to 899 probes: about 17, upper bound.

## Daily procedure

1. Get the need for each remaining country with `--dry-run`. Exclude `au`
   and `lu`, which are complete.
2. Pick a set of countries whose total need is **at most 899**. Then the run
   completes the whole set. Never add a country that pushes the total over
   899: the cap cuts by site id, not by country, so the extra country would
   make another one partial for no gain.
3. If more than about 100 calls remain after a complete set, start a second
   run for the next country with the remaining budget. A second run spends
   one more validation call.
4. Start the run as a background job:

   ```
   .venv/bin/python -m scripts.pws_catalogue --country <codes> --daily-cap 900 --max-probes 900
   ```

5. Check the exit code, `state/wu_probe_budget.json` (900 or less),
   `app/pws/manifest.json` and the country files.
6. When the cache answers every site in every valid country, pause the
   scheduled task.

`app/sites.csv` is sorted by site id, not by country. The script probes
needing sites in file order. Never rely on the order of `--country`.

## Rules

- Do not commit.
- Keep the cap at 900 calls per day.
- One run per UTC day.
