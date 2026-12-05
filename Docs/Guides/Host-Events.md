# Optional host-owned decision events (experimental Python prototype)

The host can choose how to store **events** independently of quota state. By default there is no event sink, event queue, external service or Redis dependency. In-process `Engine` needs no database; it loses state on restart. `SQLiteEngine` is an optional, single-host persistent quota/observation store, not a general host database or a supported production recovery system. A host can use either engine and separately wire a callback to hand check results to its own database, queue, stream or Redis. **This callback does not replace the engine's quota store**, and an application database or Redis is not automatically a supported backend for atomic Archx quotas or matching.

```python
from queue import Queue, Full
from engine import Engine, policy
from service import RequestService

pending = Queue(maxsize=256)
def offer_event(event):
    try:
        pending.put_nowait(event)
    except Full:
        pass  # explicitly accept loss; never block the rate-limit decision

gate = RequestService(Engine(policy()), event_sink=offer_event)
# A separately managed, authorized host worker may consume pending events and
# export them to its own destination. Every host must still enforce decisions.
```

The hook is called synchronously in the request thread **after** each completed `RequestService.check` (and with `unexpected` if it raises), not for malformed HTTP rejected before the service, challenge calls, direct engine calls, or other routes. It receives a new fixed-shape dict with `schema` (1), `decision`, `reason` and `relation`; unknown result values are replaced with `unexpected` or `None`. There are no account names, messages, peer addresses, signal values, ciphertext, nonces or provider tokens in this default event. Exceptions from the hook are suppressed and do not change a decision or mask an original exception; callback side effects cannot be rolled back. The callback is trusted in-process code: it can block, crash the process, access memory, or deliberately interfere with the service. Bound its work and time, manage lifecycle and concurrency, never log exceptions containing sensitive material, and provide a bounded non-blocking queue with an explicit overflow policy. This example **drops** full-queue events; it is not durable, complete, ordered across processes, an audit log, or a reliable source of exact counts. Host workers need their own authenticated transport, authorization, retention, deletion and recovery controls. The hook supplies no endpoint, timestamp, identity or aggregation; the host may add a timestamp while consuming events, accounting for delays and clock errors.

## Explicit sensitive-signal opt-in

If the operator actually needs IP and device signal values, opt in separately:

```python
gate = RequestService(engine, event_sink=offer_event, event_include_raw=True)
```

`raw` is attached **only after** successful decryption/replay handling (when applicable) and request validation, and contains `peer_ip` and a `signals` map of the validated normalized values, not the original byte stream. It can occur even when a later policy, provider or quota decision denies the request. Earlier denials, malformed input and collection errors omit `raw` entirely; absence does not mean the client had no signals. Nonces, provider tokens, ciphertext, account names, timestamps and arbitrary request fields are never included. Normalization makes this insufficient as a byte-exact raw request capture. Even in sealed mode, this option deliberately releases plaintext values to trusted host code after decryption. Values can identify or correlate individuals, can be forged by clients, and an IP may be shared behind NAT. Provide notice and an appropriate legal basis/consent; restrict who can configure, receive, access, retain and delete this data, protect all intermediaries and backups, avoid logs and never send it to third-party services by default. Do not enable it merely to obtain counts. No observer can guarantee sanitization of code or systems supplied by the host.

## Redis and frequent callers

Redis integration and hot/cold routing are **not implemented**. If added, Redis should initially be a disposable derived index/cache, not the only authoritative copy of any quota, replay marker or history; eviction, restart, failover and cross-store races must never silently reset enforcement. The host must decide a trusted key (a raw IP is not a person), a sliding window such as five hours, an explicit frequency threshold, retention and privacy rules, cache-loss/rebuild and query behavior, and consistency under concurrent requests. This best-effort hook drops events and cannot provide authoritative five-hour counts or a complete frequent-caller list. Routing frequent callers solely to Redis and others solely to a database without a verified common source of truth could lose or split security state. The selected backend, atomicity, availability and Redis/database failure behavior require design and tests before such a feature is enabled.

`tests/test_service_events.py` uses synthetic values to test disabled defaults, raw opt-in, early rejections, sealed-body token omission, sink failures, concurrency and SQLite integration. It does not test Redis, durable delivery, real-user data, distributed ordering or a production deployment.
