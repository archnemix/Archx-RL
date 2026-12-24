# Separate C, Python and JavaScript coverage — final code

Partial synthetic reports for commit `89f19cd` (2026-12-24), produced by `tools/coverage_smoke.sh` as three **separate** reports. This file retains the actual measured outputs; it sets no threshold, makes no quality claim and must not be reduced to one combined number.

## Provenance

- **Hosted:** [Synthetic coverage run 51601072533](https://github.com/archnemix/Archx-RL/actions/runs/51601072533) on `89f19cd` — success; artifact `synthetic-coverage-51601072533` (45,099 bytes, GitHub retention 7 days) containing `c/`, `python/` and `javascript/` reports.
- **Local reproduction (same script):** `sh tools/coverage_smoke.sh /tmp/archx-coverage-local` — exit 0 on the same commit with GCC/gcov 12.2.0, Node v22.22.3, Python 3.11 + `tests/requirements-coverage.txt`. The three summaries below are that run's verbatim outputs (the hosted artifact holds the equivalent files).

## C — GCC/gcov (one synthetic ABI test against a synthetic collector)

| File | Lines executed | Branches executed | Taken at least once | Calls executed |
| --- | --- | --- | --- | --- |
| src/archx.c | 78.01% of 432 | 92.99% of 571 | 59.54% of 571 | 60.00% of 155 |
| src/json.c | 64.25% of 179 | 59.35% of 246 | 35.77% of 246 | 64.29% of 28 |
| src/platform_linux.c | 37.50% of 16 | 46.15% of 26 | 23.08% of 26 | 50.00% of 2 |
| src/platform_posix.c | 100.00% of 31 | 100.00% of 46 | 56.52% of 46 | 100.00% of 7 |
| src/sha256.c | 80.41% of 97 | 54.55% of 44 | 52.27% of 44 | 66.67% of 18 |
| src/signals.c | 100.00% of 22 | 100.00% of 32 | 65.62% of 32 | none |
| src/store.c | 75.47% of 106 | 81.48% of 108 | 44.44% of 108 | 72.22% of 18 |
| tests/platform/synthetic_collector.c | 85.71% of 28 | 83.33% of 24 | 62.50% of 24 | 100.00% of 1 |
| tests/platform/test_core_synthetic.c | 100.00% of 100 | 100.00% of 146 | 50.68% of 146 | 57.94% of 126 |

Scope: instrumented objects for one synthetic core ABI test only — not real Linux collection, Windows/macOS product code, every C test, fuzzing or sanitizers. Raw `.gcov` files accompany this table in the artifact.

## Python — coverage.py line/branch over `demo/` (selected synthetic test set)

Selected tests: `test_limiter_model`, `test_replay_model`, `test_sqlite_engine`, `test_sqlite_startup_modes`, `test_service_events`, `test_event_outbox`, `test_frequency_worker`, `test_empty_key_rotation`, `test_sqlite_snapshot`, `test_sqlite_busy_diagnostic`, `test_security`, `test_transport_key_rotation`.

```
Name                             Stmts   Miss Branch BrPart  Cover
demo/bounded_server.py              98     82     24      0    13%
demo/client.py                     173     87     74     15    42%
demo/create_sealed_keys.py           7      7      0      0     0%
demo/empty_key_rotation.py          40      2     18      4    90%
demo/empty_schema_migration.py      69     69     26      0     0%
demo/engine.py                     245     37    116     30    80%
demo/event_outbox.py               183     14     50      7    91%
demo/expiry_heap.py                 55      1     18      2    96%
demo/frequency_worker.py            69      5     16      2    92%
demo/frozen_backup.py              223    179     56      6    18%
demo/legacy_schema_bridge.py       107    107     26      0     0%
demo/maintenance.py                 42     42     14      0     0%
demo/metrics.py                     42     11      8      3    68%
demo/observation_index.py           87      2     34      2    97%
demo/policy_migration.py            57     45     24      1    16%
demo/postgres_admin.py              35     35      6      0     0%
demo/postgres_backup.py            213    213     86      0     0%
demo/postgres_backup_admin.py       43     43     12      0     0%
demo/postgres_engine.py            249    249     82      0     0%
demo/postgres_schema_admin.py       36     36     10      0     0%
demo/proxy.py                       23     11     12      3    43%
demo/quarantine_backup.py          131    131     30      0     0%
demo/redis_frequency.py             58     30     28      7    41%
demo/refresh_reputation.py           6      6      0      0     0%
demo/replay.py                     198     17     52     10    89%
demo/retention.py                   81     81     40      0     0%
demo/sealed_payload.py             106      5     34      6    92%
demo/security.py                   102      7     58     20    79%
demo/server.py                     239     93     78     21    56%
demo/service.py                    151     31     56     11    79%
demo/signal_validation.py           55     23     38      7    51%
demo/sqlite_admin.py                87     87     22      0     0%
demo/sqlite_engine.py              277     15     78      5    94%
demo/sqlite_snapshot.py             59      5     20      6    86%
demo/versioned_key_rotation.py      64     21     18      6    65%
TOTAL                             3710   1829   1264    174    48%
```

Scope: the selected tests above only. Modules at or near 0% (PostgreSQL engine/backup/admin CLIs, SQLite admin/migrations, quarantine, retention, maintenance, bridge) are outside this selected set—their own suites run separately and are not folded in. `coverage.xml` accompanies this table in the artifact. These are measured outputs of one run on one toolchain, not a target.

## JavaScript — V8 function/range records (Node binding + browser bundle under Node)

```json
{
  "description": "V8 function/range records across synthetic Node test processes; not line/branch coverage or Chromium coverage.",
  "targets": {
    "bindings/node/index.js": {
      "process_scripts": 1,
      "function_records": 16,
      "executed_function_records": 14,
      "range_records": 47,
      "executed_range_records": 29
    },
    "build/browser/archx-client.mjs (bundled dependencies)": {
      "process_scripts": 2,
      "function_records": 660,
      "executed_function_records": 109,
      "range_records": 940,
      "executed_range_records": 209
    }
  }
}
```

Scope: V8 records summed per process; functions may duplicate; these are **not** line/branch percentages, the bundle contains third-party code, and this is **not** Chromium or browser-instrumented coverage (see `Docs/Research/Synthetic-Coverage.md`).

## Characterization

Three separate real reports were produced and retained for the final code (hosted artifact + this record). Coverage measures execution, not test quality, security or readiness; reports are partial by construction, toolchain-dependent, and must stay separate—no combined percentage exists or should be computed. Thresholds are deliberately absent.
