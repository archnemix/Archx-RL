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

A separately [configured local event outbox](Event-Outbox.md) can retain fixed-category events that the host explicitly enqueues until acknowledgement. It is not atomic with the gate, cannot make this best-effort callback reliable, and rejects raw event data. No outbox is enabled by default.

## Explicit sensitive-signal opt-in

If the operator actually needs IP and device signal values, opt in separately:

```python
gate = RequestService(engine, event_sink=offer_event, event_include_raw=True)
```

`raw` is attached **only after** successful decryption/replay handling (when applicable) and request validation, and contains `peer_ip` and a `signals` map of the validated normalized values, not the original byte stream. It can occur even when a later policy, provider or quota decision denies the request. Earlier denials, malformed input and collection errors omit `raw` entirely; absence does not mean the client had no signals. Nonces, provider tokens, ciphertext, account names, timestamps and arbitrary request fields are never included. Normalization makes this insufficient as a byte-exact raw request capture. Even in sealed mode, this option deliberately releases plaintext values to trusted host code after decryption. Values can identify or correlate individuals, can be forged by clients, and an IP may be shared behind NAT. Provide notice and an appropriate legal basis/consent; restrict who can configure, receive, access, retain and delete this data, protect all intermediaries and backups, avoid logs and never send it to third-party services by default. Do not enable it merely to obtain counts. No observer can guarantee sanitization of code or systems supplied by the host.

## Redis and frequent callers

An explicitly wired experimental [Redis frequent-caller index](Redis-Frequency.md) can track pseudonyms derived from **host-authenticated** identities over a configurable window (five hours by default), with an operator-chosen threshold. It is a disposable derived index, not the source of truth for quota state. Both frequent and infrequent callers retain their quota state in the selected engine; routing frequent callers solely to Redis could lose security state. The callback shown above carries no identity, and its events can be dropped; a host must separately provide trusted identity and use a bounded worker. Neither this hook nor the index gives authoritative counts or a complete list.

`tests/test_service_events.py` uses synthetic values to test disabled defaults, raw opt-in, early rejections, sealed-body token omission, sink failures, concurrency and SQLite integration. It does not test durable delivery, real-user data, distributed ordering or a production deployment. Separate tests exercise the optional local Redis index.
