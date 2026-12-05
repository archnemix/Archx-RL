# Optional local event outbox (experimental)

The host may **explicitly** create a separate SQLite queue to retain fixed-category events until it acknowledges them. Nothing is created or enabled by default. The queue is separate from the quota database and does **not** change which database stores rate limits. This is an experimental single-host component, not a supported distributed queue, external-database adapter, production audit log, or general database recovery solution.

The outbox accepts only `RequestService`'s non-sensitive fixed-shape event (`schema`, `decision`, `reason`, `relation`). It rejects raw-signal events and arbitrary extra fields; it does not persist IPs, device signals, account names, provider tokens or raw requests. Event IDs and receipts must nevertheless be treated as linkable sensitive data. Existing separate [raw event opt-in](Host-Events.md) is not stored by this component.

## Creation and retry

Use a private directory and file controlled by the host. Creation is explicit and exclusive; normal restarts open the existing file and fail if it is missing. The same capacity must be supplied by all processes. Never point this at an application's existing database, the quota database or untrusted paths. Control the directory and **all ancestors**; protect the database, WAL, backups, receipts and filesystem snapshots.

```python
from event_outbox import SQLiteEventOutbox

# One-time setup only; fails if this path or SQLite sidecars already exist.
queue = SQLiteEventOutbox(private_event_path, max_pending=10000, open_mode='create-new')

# Normal restart: does not create a missing file.
queue = SQLiteEventOutbox(private_event_path, max_pending=10000)

# The host creates and retains one random 128-bit lowercase hexadecimal ID per
# logical event, independent of user identity. Example only: generate it with
# secrets.token_hex(16), store it in host-owned durable idempotency context, and
# reuse it if an enqueue outcome is ambiguous.
receipt = queue.enqueue(stable_event_id, fixed_category_event)

# In a separately managed, authorized delivery worker:
for item in queue.peek(limit=100):
    # send_and_confirm is host code, not provided by Archx. It must return True
    # only after the receiver durably accepts this event ID and its effect.
    if send_and_confirm(item['event_id'], item['event']) is True:
        queue.ack(item['event_id'], item['receipt'])
```

`enqueue` returns an opaque receipt after SQLite reports commit. A pending event retried with the same ID and the same payload returns the same receipt; a different payload conflicts. Full queues raise `OutboxFull` instead of evicting an event. Storage failures raise sanitized `OutboxUnavailable`; a commit error may be ambiguous. The host must handle and monitor failures, choose backpressure or loss policy, preserve IDs across retries and avoid leaking exception context. If an event has already been acknowledged and its ID is later reused, it is a new queued instance; the queue has no permanent deduplication tombstones. A fresh receipt prevents a stale acknowledgement from deleting that new instance, but it does **not** make reusing IDs safe at the receiver. IDs must be globally unique for the host's required deduplication horizon.

`peek` returns at most 100 oldest pending records without removing them; multiple readers may see and deliver the same record. Only after a receiver's durable acknowledgement should the host call `ack` with the exact ID and receipt. A crash, timeout or lost response after the receiver commits can cause a duplicate delivery. A receiver requiring one effect must atomically deduplicate the stable event ID with that effect in its own database transaction, and retain the deduplication record for the full retry horizon. This implementation supplies no network client, consumer, authentication, TLS, automatic retries, leases, global ordering, receipt retention or deduplication service. Acknowledgement or commit failure may itself be ambiguous. Protect receipts: anyone who can invoke `ack` with a matching receipt can remove the pending entry.

## What this does and does not guarantee

The queue uses SQLite WAL transactions and requests `synchronous=FULL`, verifies its private file, expected schema and capacity, and makes each enqueue or acknowledgement a separate SQLite transaction. Cooperating processes serialize writes to one local file. For an event that actually committed and whose queue has not been lost, rolled back, corrupted or tampered with, a restarted instance can read it until acknowledged. An error after commit may be indistinguishable from an error before commit. File replacement checks are best-effort and do not prevent path races, in-place modification, inode reuse, stale copies or rollback before startup. OS, filesystem, hardware, power loss, directory synchronization, backups and restore can invalidate durability. No guaranteed secure deletion is provided; deleted events may persist in WAL, storage or backups. Capacity counts records, not disk bytes, and operations may block on locks or I/O beyond a desired request deadline.

**Queue acceptance is not atomic with `RequestService.check` or the host's business operation.** A process may exit after a quota charge or decision but before enqueue; malformed requests rejected before the gate are not captured. Worse, `RequestService` intentionally suppresses exceptions from its optional `event_sink`: directly passing `queue.enqueue` through a sink wrapper can silently lose events on full/storage failure while a request still succeeds. Do not treat this queue or the existing hook as a complete or reliable event stream. The host must explicitly handle enqueue results and failures, and arrange its own lifecycle, monitoring, trusted IDs, privacy, retention, secure transport and authentication. If complete event auditing or atomic quota/event/business effects are required, a separately designed shared transaction/outbox and recovery protocol are still needed.

`tests/test_event_outbox.py` uses synthetic local data. It covers private creation and restart, ID conflicts and bounded capacity, concurrent processes, failures, schema/path checks, actual process exits before and after enqueue/ack commits, ambiguous-commit retry, readonly storage, and local HTTP/SQLite receiver deduplication with a deliberately unsuccessful post-commit response. A negative test demonstrates loss when a full outbox is wired to the exception-suppressing gate callback. These are not tests of power loss, external providers, distributed storage, physical erasure, production authorization or a complete end-to-end audit guarantee.
