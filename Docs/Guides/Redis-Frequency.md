# Optional Redis frequent-caller index (experimental)

This optional, **disabled-by-default** component lets a host keep a disposable index of callers it has observed frequently. It does not create a Redis connection, thread, event hook, endpoint or dependency unless the host explicitly wires one. It does not replace the memory or SQLite quota store. With SQLite, quota state and pseudonymous observations remain in SQLite for **both** frequent and infrequent callers; Redis holds a derived, lossy frequency index. This deliberately differs from storing frequent callers *only* in Redis: eviction or Redis loss must not reset security state. No general host-supplied database adapter, Redis quota backend, or distributed production storage is provided.

The default window is five hours (18,000 seconds); the host **must choose** the threshold, for example 20 calls, and may configure 1 second to 7 days. Twenty is an example, not an agreed release budget or recommended production threshold. Calls in `(Redis time - window, Redis time]` count. At or above the threshold the pseudonym appears in `frequent(limit=...)`; it disappears from results after enough calls age out. Only the latest threshold timestamps per caller are kept, with expiry. At most `limit` results (1–1,000) are returned, ordered by the time their frequency status expires; there is no pagination or stable ordering for ties. Each call to `record` represents one host-selected event; choose and document which requests the host records. It is not necessarily every incoming HTTP request, nor a verified count of unique people.

## Host wiring

Install the host-chosen Redis client separately; the synthetic tests use `redis==5.2.1` with Redis 7.2.11. Supply a preconfigured authenticated/TLS-protected client appropriate to your infrastructure, a unique namespace and an independent randomly generated secret of at least 32 bytes stored in a secret manager. All workers in one namespace must use the same secret, window and threshold; live configuration mismatches are rejected while the Redis configuration marker exists. Use a new namespace when changing them. Do not put real credentials into source, command lines, logs or chat.

```python
from redis_frequency import RedisFrequencyIndex

# client, private_secret, and authenticated_principal are supplied by the host.
# The client must have finite connection and I/O timeouts and EVAL permissions.
index = RedisFrequencyIndex(client, secret=private_secret, namespace='my-service',
                            threshold=20)  # default five-hour window

# In a host-managed bounded worker, after receiving a queued request event:
index.record(authenticated_principal)

# In a separately authorized management context:
opaque_tokens = index.frequent(limit=100)
```

**Do not call Redis synchronously on a request thread** as a normal integration: network calls may stall. Enqueue the trusted host principal into a bounded non-blocking queue and have a managed worker call `record` with finite Redis timeouts. Decide explicitly what happens when the queue is full, the process exits or Redis fails; never retry ambiguously committed records as though they were exactly once. Authorize and rate-limit queries. Only the host can map opaque results to its authorized user records (e.g. derive `index.token(principal)` while checking its own records); no names or mapping are stored by this component. Treat the queue, secret, token mapping and results as sensitive. Use a verified authenticated host identity, **not** an account field, IP address or hardware signal submitted by an untrusted client. A shared IP is not a unique person. A malicious client can fabricate device signals.

The index stores HMAC-SHA256 pseudonyms, not raw principal, IP, signal or account values. Pseudonyms and timestamps are still linkable personal data. Protect Redis, network transport, keys, data access, backups and logs; set a retention and deletion policy, establish appropriate authority/notice and do not expose Redis to clients. Redis can retain data in replicas, backups, logs or persisted files after TTL; this feature does not guarantee physical erasure. Do not put secrets in Redis URLs in logs. The host must bound distinct callers, queues, traffic and Redis memory: per-caller timestamps are bounded by the threshold and expire, but the number of caller keys is not globally bounded. The cache can consume substantial memory and Lua scripts share Redis server resources.

## Limitations and evidence

Redis time is not rollback-resistant. Eviction, data loss, failover, dropped queues, retries, duplicate events, clocks, inconsistent configuration and concurrent hosts can produce missing or incorrect results. Partial eviction of per-caller keys can temporarily leave a stale index entry; the index is not an audit log, billing system, authoritative five-hour count, complete list or evidence that a person is abusive. Do not make a security or quota decision using it. Configuration validation cannot prevent inconsistent writers after marker eviction; Redis is trusted, and failures are surfaced to the host worker. The synchronous methods do not internally catch Redis errors. Atomic Lua updates are scoped to one Redis instance; Redis Cluster, failover, multi-region behavior, redis ACLs and TLS are not validated by these tests. Namespace keys share a Redis Cluster hash tag, but that alone is not evidence of Cluster support.

`tests/test_redis_frequency.py` exercises a real, disposable local Redis via a private Unix socket and synthetic data. It tests configuration, TTL, a short actual sliding window, threshold, concurrent updates, bounded result and per-caller history, mismatch, no raw identities in keys, and a local HTTP-to-SQLite flow where Redis is stopped and an SQLite restart still denies an over-quota request. The five-hour test checks configuration and threshold, **not a five-hour real-duration test**. These tests do not establish production behavior, a complete distributed database backend, physical deletion, provider validation or release soak budgets.
