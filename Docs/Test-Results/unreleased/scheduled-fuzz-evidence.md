# Scheduled-fuzz evidence

This file records actual `Synthetic extended fuzz` (`.github/workflows/scheduled-fuzz.yml`) runs, distinguished by trigger event. It exists to satisfy checklist item 41.2 with real runs rather than manually invoked tests.

## Genuine scheduled runs (event: `schedule`, default branch `main`)

| Run | Created (UTC) | Commit | Result | Steps |
| --- | --- | --- | --- | --- |
| [51049411434](https://github.com/archnemix/Archx-RL/actions/runs/51049411434) | 2026-12-22 11:46 | `50d923d` | success | Install deps: success; Synthetic C firmware fuzz: success; Synthetic C JSON config and profile fuzz: success; Synthetic Python normalization and sealed-envelope fuzz: success |
| [49684208171](https://github.com/archnemix/Archx-RL/actions/runs/49684208171) | 2026-12-16 00:31 | `50d923d` | success | Install deps: success; Synthetic C firmware fuzz: success; Synthetic C JSON config and profile fuzz: success; Synthetic Python normalization and sealed-envelope fuzz: success |

Both runs fired from the workflow's weekly cron (`19 4 * * 2`) while the file was on the default branch; GitHub schedules can queue late, which explains timestamps away from the nominal slot. Each runs the three targets for **30 seconds** (`ARCHX_FUZZ_SECONDS=30`): `tests/fuzz_smbios.sh`, `tests/fuzz_core.sh`, `tests/fuzz_python.sh`.

## Runs that are NOT scheduled evidence

Push-triggered runs of the same workflow on session branches, for example [51581490726](https://github.com/archnemix/Archx-RL/actions/runs/51581490726) on `191806a` (all three steps green, 30 s each), are real runs of the same targets but with event `push`; they do not substitute for schedule evidence and are recorded separately in the work log. No `workflow_dispatch` (manual) run of this workflow exists, so no manual run is being counted anywhere.

## Limits

- A 30-second fixed-duration smoke proves each target executes its assertions without crashing for the window; it is **not** a coverage guarantee, a crash-free history, or fuzzing evidence for code paths outside the six mapped areas (mapping in checklist item 41.1).
- Both scheduled runs executed on `50d923d`. Later commits on the session branch are covered by push-triggered runs of the same workflow (for example `51581490726` on `191806a`), not by the cron, which only fires from the default branch until the pull request merges.
- The workflow uploads no artifacts; this file preserves the run identities, trigger, commits and step results available from the Actions API. Raw job-log downloads are not retrievable from this sandbox (results-receiver host outside the allowed network), so no log excerpts are quoted here.
