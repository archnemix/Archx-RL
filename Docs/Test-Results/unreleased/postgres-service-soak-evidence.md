# Synthetic shared-PostgreSQL service evidence

These are **synthetic, single-host tests** of an experimental backend, not a production benchmark or proof of safe multi-server failover. Two separate HTTP server processes and one PostgreSQL primary run on the same GitHub-hosted VM. The client also runs on that VM and sends synthetic HTTP requests over loopback. There are no independent hosts, real provider credentials, production traffic, TLS, real network partition or primary failover in these throughput runs. A test at 52 requests/second shows behavior at that offered load, **not the maximum capacity** or a guarantee for other machines and traffic.

## Two-hour run: passed selected synthetic target

- [Original GitHub run and downloadable `synthetic-postgres-two-hour-47628404850` artifact](https://github.com/archnemix/Archx-RL/actions/runs/47628404850), tested commit [`8bf3fc4`](https://github.com/archnemix/Archx-RL/commit/8bf3fc43093e9866591c24b7846ff3205ceff7a5).
- [GitHub-verified extraction of the original artifact, with summary and annotations](https://github.com/archnemix/Archx-RL/actions/runs/47640465312). The original run completed successfully; the extraction validates and reproduces only allowlisted aggregate metrics. The artifact is retained by GitHub for 30 days, not permanently.
- Wall time **7,200.006 s**; **374,400 scheduled and completed**, all allowed; offered **52 requests/s**, completed **52.0 requests/s**; queue-inclusive **p95 0.025189 s**.
- Injected application-to-database connection refusal returned `storage_error`; after removal, the next allowed result took **0.025 s**. Separately, a real held database guard-row lock produced `storage_error`; after release, recovery took **0.288 s**. These are controlled local faults, not a real inter-host outage or failover.
- The actual CPU model, CPU count, RAM and disk **were not recorded for this run**. The runner label alone does not establish them; do not attribute the next run's measurements to this machine.

## 70-second run: runner specifications recorded

- [GitHub verification run, annotations, summary and downloadable `synthetic-postgres-short-soak-47640572909` artifact](https://github.com/archnemix/Archx-RL/actions/runs/47640572909), tested commit [`473f7da`](https://github.com/archnemix/Archx-RL/commit/473f7daa8b00620373d09bf66b218dc93726a297). The research job also ran the database/replay tests, saturation simulation and stale-promotion rejection/unsafe-bypass test.
- Runner reported **AMD EPYC 7763**, **4 logical CPUs** and CPU affinity of **4**; **16,367,500 KiB** reported system memory; **154,894,188,544 bytes** filesystem total; **Ubuntu 24.04.5 LTS x86-64**, **Python 3.12.16**, **PostgreSQL server 16.16**. These are reported virtual-runner characteristics, not dedicated physical hardware or a measurement of disk speed. Memory is the operating system's reported total, not necessarily an effective container limit.
- Wall time **70.036 s**; **3,640 scheduled and completed**, all allowed; offered **52 requests/s**, completed **51.974 requests/s**; queue-inclusive **p95 0.057665 s**.
- Simulated connection refusal recovered in **0.033 s**; held guard-row-lock recovery took **0.180 s**. The short run passed its smoke assertions, but cannot by itself establish the selected **two-hour** target.

## Future runs and interpretation

The [two-hour workflow](../../../.github/workflows/postgres-two-hour-soak.yml) now records an allowlisted CPU model, logical CPU/affinity counts, OS-reported memory, filesystem size and software versions **on the same runner as the test**. It publishes aggregate results and specifications in the GitHub run summary and annotations and uploads the evidence artifact. The short [research workflow](../../../.github/workflows/postgres-research.yml) does the same for its 70-second smoke test. [Reporting tests](../../../tests/test_postgres_soak_report.py) check bounded input and suppress untrusted fields and error details. No raw hardware identifiers, keys, credentials or real user data are required.

A [new two-hour run](https://github.com/archnemix/Archx-RL/actions/runs/47640572928) was started with hardware recording; it is **not evidence of success until GitHub reports completion and its output is reviewed**. Future results may differ. The experimental adapter still needs independent fencing and tested safe recovery before it can meet the multi-server failure requirement; a passing load test does not resolve that limitation.
