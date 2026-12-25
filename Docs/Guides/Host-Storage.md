# Host-owned atomic storage option (experimental)

This document specifies the atomic, authoritative host storage option selected in the release gate. It is a specification, not a claim of a supported production backend: no backend is generally supported today. The host must supply and own the storage; this repository supplies the contract, the atomicity boundary and the fail-closed semantics, not the database, the deployment or the failover strategy.

The independent callback ([Host-Events](Host-Events.md)) and the lossy frequent-caller [index](Redis-Frequency.md) are **not** equivalent to this option. Both are lossy, non-atomic or non-authoritative; neither may be used for quota, matching, auditing or security decisions. The [event outbox](Event-Outbox.md) is likewise not atomic with the gate.

## What the host owns

The host owns: storage connection(s), schema and namespace, secrets, migrations and backup/restore policy, high-availability and failover strategy, monitoring and capacity, retention and deletion, and the decision that a given row is authoritative. `PostgresEngine` is the current implementation of this contract (see its experimental status in the [PostgreSQL engine doc](../Research/PostgreSQL-Engine.md)): the host supplies a `connect()` factory and an explicit opt-in, and every decision's writes commit in one transaction on that storage.

This option is not in-process (process-local state is not authoritative), not SQLite-over-network (single-host-only), not Redis (derived index, never authority), and not the event callback. All quota windows, observations, signals and replay state must live in the host's authoritative storage in one transaction per gated decision.

## Atomicity boundary

The atomic unit in the storage authority is a gated decision's own transaction:

1. Resolve peer, signals and replay state; charge nothing yet. (Replay consume is a separate single-row atomic operation; it is not inside the quota transaction and must not be presented as a single unit with the charge.)
2. In one serialized read pipeline, acquire the global guard, prune expired windows/observations, and read the quota rows, the observation rows and the meta batch (including the fence tip). The database clock is the atomic time reference; cutoffs use it directly so the cutoff cannot drift ahead of later readers.
3. Decide; a stale decision is not a stale charge.
4. In one pipelined write phase, insert or update the selected windows and observations, and commit. The chain fences the commit ahead of the database: the fence record is appended before the commit, so the fence and the stored state cannot diverge under the specified failure model.
5. After the commit, only client-state cleanup happens. Anything that fails once the write phase has begun leaves the fence ahead of the database; the engine refuses until the operator re-binds explicitly.

Atomicity is exactly this: decision + rows + fence, in one transaction, on the host's storage. There is no cross-shard atomic transaction, no cross-host global state, and no replication guarantee. A restored snapshot may be internally consistent yet stale; the current implementation detects and refuses stale restores but does not and cannot prove a fresh one — the host must fence restored copies before allowing them to become authoritative.

## Promotion and failure semantics

The host must refuse old generations and version mismatches explicitly:

- **Promotion (explicit only):** moving to a newer schema/settings version happens only through the explicit `switch_policy`/`switch_schema`/`adopt_version` operations (PostgreSQL) and the matching explicit empty-only migration (SQLite). A mismatch is refused with the current state unchanged; it never silently resets quotas, replay or observations. The generation/marker must be re-validated before any promotion, and old code/restored copies must be prevented from becoming authoritative by external controls.
- **Consistency:** the authoritative state lives in the host's storage, never in process memory. Fail-closed semantics: after a timeout, partition, failed quorum, uncertain commit, incompatible policy/key epoch, clock uncertainty, storage capacity or corrupted state, refuse — do not fall back to local independent counters. No decision may come from a stale value.
- **Failure:** an error anywhere in the atomic unit is a single `storage_error` with no partial charge, and the fence refuses until rebind. A connection dying before the write phase commits nothing, so exactly one retry on a fresh connection is safe; once the write phase begins, no retry is safe (a lost commit response may have committed) and the engine fails closed. Redis/event-callback delivery failures are not retries and never change the decision.

## Inverted index and expiry are separate

The test-and-wire checks in the [PostgreSQL engine doc](../Research/PostgreSQL-Engine.md) cover the atomic-transaction shape but only against one logically idle server. Expiry is monotonic and idempotent but not necessarily exact at every boundary; rowcount gates and probe-driven deletes keep cleanup honest (delete-then-probe, never delete-only). The inverted observation index is a disposable derived structure and is never a security decision or an audit source.

## What promotion does not mean

Procuring this option does not mean:
- distributed enforcement across hosts or databases (out of scope for this repository);
- durability across acknowledged leader failover (requires a fencing/promotion strategy the host must implement and test);
- a production, SLA-backed, or generally-supported backend (the option remains experimental until an authoritative deployment and real multi-node failure evidence are demonstrated);
- audit, billing, or forensic record (it never replaced the attestations needed for authoritative authorities);
- physical erasure of stale data (TTL windows may return old rows, caches may retain them; deletion records are the host's concern).

## Evidence and acceptance

This option is accepted only with retained evidence: correctness under hosted two-runner load, failover and fencing, backup/restore (including stale-backup rejection), idempotent promotion across restart, and recovery after controlled outage. A synthetic single-host soak is smoke, not proof of atomic multi-host enforcement. See the release-gate evidence doc for the load/latency/recovery measurements.
