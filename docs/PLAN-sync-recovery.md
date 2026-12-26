# Plan: Sync recovery (gate exception and failure alarm)

Date: 2026-11-19
Repo: `Kevin-McIsaac/paragliding_site_federation`
Scope: items 2 and 3 of the Sync diagnosis, plus the item 4 decision.

## Why this work exists

GitHub disabled the `Sync` schedule after 60 days without a commit on `main`.
The owner re-enabled it. The schedule now runs, but every run still fails.

Two faults caused 12 consecutive failures:

- **2026-08-31 to 2026-10-19 (8 runs).** The publish gate aborted the run:
  `pge:23975-lz` moved about 6 km. The published snapshot stores the landing
  `Pefkoulia` at the position of its launch `Exanthia, upper`
  (`sites/gr.json:8897`). PGE corrected the landing position. The gate reads a
  correction as reused id. The gate is right to stop, but no path accepts a
  known correction.
- **2026-10-26 to now (4 runs).** PGE returns HTTP 503. The body is an
  Infomaniak "Site en maintenance" page. This is an upstream outage. It still
  fails today.

No alarm reported either fault. The owner learned about the problem from the
disable email, 12 failures later.

Also: PR #15 (`sync/federation`) is still open. It is 9 commits behind `main`
and would remove newer data. Do not merge it. Close it.

## Worktree

The federation repo is outside the default DSH session workspace. Start a
session with this repo as the workspace, then:

```
git fetch origin
git worktree add .agents/worktrees/sync-gate-alarm -b sync-gate-alarm origin/main
```

Run all commands from the worktree. `pytest -q` runs from the repo root.
Python dependencies are `httpx` and `rapidfuzz`. Use the project `.venv`, not a
system Python.

## Item 2: accept a known key move

### Goal

Publish the corrected `pge:23975-lz` position. Keep the 5 km guard for every
other key.

### File format

Add `accepted_moves.json` at the repo root, next to `overrides.json`. A list,
because `overrides.json` is a list and one shape is easier to explain:

```json
[
  {
    "ref": "pge:23975-lz",
    "lat": 38.72000,
    "lon": 20.60000,
    "reason": "PGE corrected the Pefkoulia landing; it is about 6 km from the Exanthia upper launch."
  }
]
```

- `ref` is the published key.
- `lat` and `lon` are the corrected position, not the old one.
- `reason` is required and appears in the run notes and the PR body.
- The entry is a one-time licence, not a permanent exemption. Delete it after
  the corrected snapshot is on `main`. The next run then compares against the
  corrected snapshot and the key does not move.

### Code

1. `src/run_summary.py`
   - Add `AcceptedMove` (frozen dataclass: `ref`, `lat`, `lon`, `reason`).
   - Add `load_accepted_moves(path="accepted_moves.json") -> dict[str, AcceptedMove]`.
     Return `{}` when the file is absent. Raise `ValueError` for a malformed
     entry, in the style of `src/overrides.py`. Do not ignore a bad entry.
   - Change `check_output_health(sites, previous, accepted_moves=None)`.
   - In the moved loop (`src/run_summary.py:195-215`), skip a moved key when
     an entry exists **and** the new position is within
     `_ACCEPTED_MOVE_TOLERANCE_M` (1000 m) of the entry. Append a note:
     `accepted key move: pge:23975-lz (reason)`.
   - Change the failure note to include the new position, so the operator can
     fill the entry from one run:
     `pge:23975-lz 6 km (38.72000, 20.60000)`.

   Pinning the entry to a position is deliberate. A bare `ref` would excuse any
   later move, including a reused id. The tolerance allows a small coordinate
   nudge without a new entry.

2. `src/pipeline.py`
   - Load the list once before `check_output_health` (`src/pipeline.py:172`).
   - Pass it as the third argument.
   - Print accepted moves in the run output. `build_pr` already receives the
     health notes, so they reach the PR body.

3. `.github/workflows/sync.yml`
   - Do not add `accepted_moves.json` to `add-paths`. The owner adds the entry
     on `main` before the run. The run then publishes the corrected data.

### Tests

Add to `tests/test_publish_gates.py`:

- `test_accepts_a_listed_key_move`: a key 6 km from its old position, with an
  entry at the new position, passes and reports the accepted move.
- `test_rejects_a_listed_key_move_outside_the_tolerance`: an entry 5 km from
  the new position still fails, because the tolerance is 1 km.
- `test_rejects_a_key_move_without_an_entry`: the existing behaviour.
- `test_accepts_a_key_move_only_when_the_move_is_listed`: assert the note does
  not appear for an unlisted key.
- `test_load_accepted_moves_missing_file`: returns `{}`.
- `test_load_accepted_moves_rejects_a_bad_entry`: raises `ValueError`.

## Item 3: report failures

### Goal

A failed `Sync` run opens or updates one GitHub issue. A later success closes
it. The next outage surfaces in one day, not 60 days.

### File

Add `.github/workflows/sync-failure.yml`:

```yaml
name: Sync failure

on:
  workflow_run:
    workflows: ["Sync"]
    types: [completed]

permissions:
  issues: write

jobs:
  report:
    if: github.event.workflow_run.conclusion == 'failure'
    runs-on: ubuntu-latest
    steps:
      - name: Open or update the failure issue
        env:
          GH_TOKEN: ${{ secrets.GITHUB_TOKEN }}
          REPO: ${{ github.repository }}
          RUN_URL: ${{ github.event.workflow_run.html_url }}
          RUN_STARTED: ${{ github.event.workflow_run.run_started_at }}
        run: |
          set -euo pipefail
          gh label create sync-failure --repo "$REPO" --force \
            --color B60205 --description "A scheduled Sync run failed"
          body=$(printf '%s\n' \
            "The Sync workflow failed." \
            "" \
            "- Run: $RUN_URL" \
            "- Started: $RUN_STARTED" \
            "" \
            "The run log has the failing step.")
          number=$(gh issue list --repo "$REPO" --label sync-failure \
            --state open --json number --jq '.[0].number // empty')
          if [ -n "$number" ]; then
            gh issue comment "$number" --repo "$REPO" --body "$body"
          else
            gh issue create --repo "$REPO" --title "Sync failed" \
              --label sync-failure --body "$body"
          fi

  clear:
    if: github.event.workflow_run.conclusion == 'success'
    runs-on: ubuntu-latest
    steps:
      - name: Close the failure issue
        env:
          GH_TOKEN: ${{ secrets.GITHUB_TOKEN }}
          REPO: ${{ github.repository }}
        run: |
          set -euo pipefail
          number=$(gh issue list --repo "$REPO" --label sync-failure \
            --state open --json number --jq '.[0].number // empty')
          if [ -n "$number" ]; then
            gh issue close "$number" --repo "$REPO" \
              --comment "Sync succeeded again; closing this issue."
          fi
```

### Notes

- Use `gh` from the runner image. Do not add a third-party action. The repo
  pins actions by SHA, and a new action adds a supply-chain decision.
- `workflow_run` starts only for a workflow file on the default branch. The
  alarm is dormant until this file reaches `main`.
- Keep the `Sync` job token narrow. The alarm uses its own workflow, so
  `contents: write` and `pull-requests: write` stay scoped to the sync job.
- One issue per failure streak. Comments carry each new run link.
- Do not include the log text. A 1.5-minute log is noise in an issue. The run
  URL is the evidence.

## Verification

1. Run `pytest -q` from the worktree. All tests pass.
2. Prove the new gate test fails without the fix. Comment out the acceptance
   branch, run the test, restore it. A test that never failed proves nothing.
3. Prove the alarm fires. This needs a failing run on `main`. After the merge,
   check the issue list, not the workflow conclusion.
4. Parse the YAML before the push. GitHub validates it on push, and an invalid
   workflow only shows in the Actions tab. A local `python -c "import yaml;
   yaml.safe_load(open('.github/workflows/sync-failure.yml'))"` is enough, and
   needs PyYAML in a throwaway venv.
5. Do not run a live sync until PGE returns. It will fail at the fetch, not at
   the gate, and that proves nothing about item 2.

## Item 4: decisions

The owner decided these on 2026-11-19:

1. **Schedule policy.** Keep `schedule:` and rely on merged sync PRs. A merge
   commits to `main` and resets the 60-day timer. Do not add a heartbeat and do
   not move the trigger outside GitHub.
2. **Heartbeat.** Not chosen. No timestamp commit, and no extra history noise.
3. **External trigger.** Not chosen. No cron on a local machine.
4. **Alarm lifecycle.** Close the failure issue automatically on the next
   success, as `sync-failure.yml` does in item 3.

The remaining risk is the review step. A sync PR that sits open for 60 days
still disables the schedule, and the failure alarm does not see it. Close or
merge each sync PR within the week. If a PR stays open, the weekly comment on
the failure issue is not the signal. The open PR is.


## Order of work

1. Create the worktree.
2. Add the gate change and its tests. Run `pytest -q`.
3. Add the alarm workflow. Parse the YAML.
4. Prove the gate test fails without the fix.
5. Report the diff. Do not commit, push or merge without an explicit request.
6. After PGE returns: run the pipeline once, read the new coordinates from the
   failure note, add `accepted_moves.json`, run again.
7. Close PR #15 before the first fresh sync PR.

## Risks

- The accepted-move tolerance is a judgement call. One kilometre is small
  against a 6 km correction and large against a GPS nudge.
- The alarm needs `issues: write`. That is a real permission. It is limited to
  one workflow and one label.
- The alarm cannot run until the file is on `main`. The first useful proof is
  the next failing run after the merge.
- The alarm sees a failed run, not an unmerged PR. A green sync that nobody
  merges still lets the 60-day timer expire. The decision in item 4 accepts
  that risk, so the review must happen in the same week.
