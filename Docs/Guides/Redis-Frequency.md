# Optional Redis frequent-caller index (experimental)

This optional, **disabled-by-default** component lets a host keep a disposable index of callers it has observed frequently. It does not create a Redis connection, thread, event hook, endpoint or dependency unless the host explicitly wires one. It does not replace the memory or SQLite quota store. With SQLite, quota state and pseudonymous observations remain in SQLite for **both** frequent and infrequent callers; Redis holds a derived, lossy frequency index. This deliberately differs from storing frequent callers *only* in Redis: eviction or Redis loss must not reset security state. No general host-supplied database adapter, Redis quota backend, or distributed production storage is provided.

The default window is five hours (18,000 seconds); the host **must choose** the threshold, for example 20 calls, and may configure 1 second to 7 days. Twenty is an example, not an agreed release budget or recommended production threshold. Calls in `(Redis time - window, Redis time]` count. At or above the threshold the pseudonym appears in `frequent(limit=...)`; it disappears from results after enough calls age out. Only the latest threshold timestamps per caller are kept, with expiry. At most `limit` results (1–1,000) are returned, ordered by the time their frequency status expires; there is no pagination or stable ordering for ties. Each call to `record` represents one host-selected event; choose and document which requests the host records. It is not necessarily every incoming HTTP request, nor a verified count of unique people.

## Promotion, expiration, consistency and failure semantics

This is the contract R.3 selected for the frequent-caller tier. Explicitly:

- **Promotion is a threshold, never an authority.** A caller becomes "frequent" when its count `(now - window, now]` reaches the host-chosen threshold; the pseudonym appears in `frequent(limit=...)` at that point and disappears after the threshold timestamps age out. Promotion says *only* that a caller crossed this threshold over this window. It is not quota enforcement, matching, audit, an abusive-human verdict or an authoritative security signal. Quota and security state remain in the selected engine; frequent callers are not moved into Redis.
- **Expiration is TTL-anchored.** Every key has a TTL (`window + 1000 ms`) the host must not assume to be precise; per-caller timestamps are bounded by the threshold and expire by Redis time. The index is never a physical erasure guarantee — replicas, backups, logs and persisted files may retain data after TTL.
- **Consistency is one atomic Lua script per record/read.** Every mutation is one atomic `EVAL` scoped to one Redis instance (not Redis Cluster, failover or multi-region). Writers in one namespace must use the same secret, window and threshold; live configuration mismatches are rejected while the marker exists. Redis is trusted; an evicted configuration marker cannot be detected, and the host must re-check and treat failure as indistinguishable.
- **Failure is bounded and non-retried.** The worker makes one attempt per item, increments a fixed failure counter, and does not retry after an ambiguous failure. Process exit loses pending events (bounded by the queue bound). Counters are process-local and not delivery receipts. Redis failures are surfaced to the caller (`frequent`/`record` raise) and to the host worker; they never change a gate decision.
- **The worker is bounded and opt-in.** Offers before `start`, after `close`, or when full return false; at most one in-flight item is additional to the queue bound. `close` refuses new events and waits up to the supplied timeout; a stalled Redis call cannot be cancelled, and the daemon thread can remain alive after `False`. `offer` never performs network I/O and never blocks on it.

No pagination, stable tie-ordering, exactly-once delivery, physical erasure, rollback resistance, cross-host agreement or audit trail is provided. Redis is a derived, lossy index, never an authoritative five-hour count, billing record, complete list or security input.

## Host wiring

Install the host-chosen Redis client separately; the synthetic tests use `redis==5.2.1` with Redis 7.2.11. Supply a preconfigured authenticated/TLS-protected client appropriate to your infrastructure, a unique namespace and an independent randomly generated secret of at least 32 bytes stored in a secret manager. All workers in one namespace must use the same secret, window and threshold; live configuration mismatches are rejected while the Redis configuration marker exists. Use a new namespace when changing them. Do not put real credentials into source, command lines, logs or chat.

```python
from redis_frequency import RedisFrequencyIndex
from frequency_worker import FrequencyWorker

# client, private_secret, and authenticated_principal are supplied by the host.
# The client must have finite connection and I/O timeouts and EVAL permissions.
index = RedisFrequencyIndex(client, secret=private_secret, namespace='my-service',
                            threshold=20)  # default five-hour window
worker = FrequencyWorker(index, max_pending=256)
worker.start()  # explicit opt-in; once per host worker process

# After the host has independently authenticated a principal and evaluated a request:
try:
    queued = worker.offer(authenticated_principal)  # False means closed or full
except Exception:
    queued = False  # host handles instrumentation failure without altering the decision

# In a separately authorized management context (network I/O may block):
opaque_tokens = index.frequent(limit=100)

# During shutdown, stop offers first. False means a blocked worker did not stop.
stopped = worker.close(timeout=2)
counts = worker.snapshot()  # accepted, dropped, delivered, failed; local only
```

**Do not call Redis synchronously on a request thread** as a normal integration: network calls may stall. `FrequencyWorker.offer` derives a pseudonym in the caller and uses a finite in-memory queue; the worker sends only that pseudonym to Redis. It does not run network code in `offer`, but local locks and scheduling are not a hard deadline. One in-flight item is additional to the queue bound. Offers before `start`, after `close`, or when full return false. It makes one attempt per item and increments a fixed failure counter without retaining errors; no retries occur after ambiguous failures. Process exit loses pending events. `close` refuses new events and waits up to the supplied timeout for the worker to drain; a stalled Redis call cannot be cancelled, and the daemon thread can remain alive after `False`. Configure finite client timeouts, supervise shutdown, and account for drops and failures. The counts are process-local, reset on restart, and are not delivery receipts. A host may instead supply its own bounded worker. Authorize and rate-limit queries. Only the host can map opaque results to its authorized user records (e.g. derive `index.token(principal)` while checking its own records); no names or mapping are stored by this component. Treat the queue, secret, token mapping and results as sensitive. Use a verified authenticated host identity, **not** an account field, IP address or hardware signal submitted by an untrusted client. A shared IP is not a unique person. A malicious client can fabricate device signals.

The index stores HMAC-SHA256 pseudonyms, not raw principal, IP, signal or account values. Pseudonyms and timestamps are still linkable personal data. Protect Redis, network transport, keys, data access, backups and logs; set a retention and deletion policy, establish appropriate authority/notice and do not expose Redis to clients. Redis can retain data in replicas, backups, logs or persisted files after TTL; this feature does not guarantee physical erasure. Do not put secrets in Redis URLs in logs. The host must bound distinct callers, queues, traffic and Redis memory: per-caller timestamps are bounded by the threshold and expire, but the number of caller keys is not globally bounded. The cache can consume substantial memory and Lua scripts share Redis server resources.

## Limitations and evidence

Redis time is not rollback-resistant. Eviction, data loss, failover, dropped queues, retries, duplicate events, clocks, inconsistent configuration and concurrent hosts can produce missing or incorrect results. Partial eviction of per-caller keys can temporarily leave a stale index entry; the index is not an audit log, billing system, authoritative five-hour count, complete list or evidence that a person is abusive. Do not make a security or quota decision using it. Configuration validation cannot prevent inconsistent writers after marker eviction; Redis is trusted, and failures are surfaced to the host worker. The synchronous methods do not internally catch Redis errors. Atomic Lua updates are scoped to one Redis instance; Redis Cluster, failover, multi-region behavior, redis ACLs and TLS are not validated by these tests. Namespace keys share a Redis Cluster hash tag, but that alone is not evidence of Cluster support.

`tests/test_frequency_worker.py` exercises queue overflow, pseudonym-only pending data, concurrent offers, failures, stalled shutdown and local counters. `tests/test_redis_frequency.py` exercises a real, disposable local Redis via a private Unix socket and synthetic data. It tests configuration, TTL, a short actual sliding window, threshold, concurrent updates, bounded result and per-caller history, mismatch, no raw identities in keys, and a local HTTP-to-SQLite flow using the worker where Redis is stopped and an SQLite restart still denies an over-quota request. The five-hour test checks configuration and threshold, **not a five-hour real-duration test**. These tests do not establish production behavior, a complete distributed database backend, physical deletion, provider validation or release soak budgets.
