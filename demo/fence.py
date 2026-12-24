"""Independent monotonic fencing authority for the experimental stores.

This is NOT a production fence: it is a bounded, single-host-scale authority
whose purpose is to make rolled-back, cloned or stale PostgreSQL state
detectable from OUTSIDE the database. The database's own cluster/timeline
marker lives inside the data being restored, so restoring that data restores
the marker too; this store does not.

Model
-----
An append-only, HMAC-chained record log in a file that must be controlled
INDEPENDENTLY of the database (separate permissions, separate backups, ideally
separate host). Each record carries the previous record's chain tip, so the
current tip commits to the whole history. The engine stores the fence tip in
the database's meta table inside the same guarded transaction that consumes
it, creating two witnesses that must agree:

* database tip != fence tip  -> the database was restored, rolled back, cloned
  from a snapshot, or left behind by a crash between the external append and
  the database commit. The engine fails closed.
* fence file missing, empty-on-a-bound-store, truncated, tampered or opened
  with the wrong secret -> the engine fails closed.

Assumptions and limits (all explicit):
* An attacker who can write BOTH the fence store and the database can make
  them agree again; the fence must sit outside the database administrator's
  normal reach. This is an assumption, not a proven property.
* Old binaries that never call these checks are not fenced; operators must
  keep them drained, exactly as with generation fencing.
* The chain grows by one record per guarded commit (demo scale; no
  compaction). Time fields are audit metadata only, never trusted for
  ordering: the epoch and chain are authoritative.
* Co-location: in the two-runner topology the fence file lives with the
  primary; a peer that cannot reach the store cannot run fenced. Extending
  the relay for fence access is future work.
* Host compromise defeats this like every other in-repo control.
"""
import fcntl
import hashlib
import hmac
import json
import os
import time

_DOMAIN = b'archx-fence-v1\0'
_ZERO = '0' * 64
_LINE_MAX = 4096


def _mac(key, epoch, prev, reason, stamp):
    material = json.dumps([epoch, prev, reason, stamp], separators=(',', ':')).encode('utf-8')
    return hmac.new(key, _DOMAIN + material, hashlib.sha256).hexdigest()


def _tip_of(prev, mac):
    return hashlib.sha256(bytes.fromhex(prev) + bytes.fromhex(mac)).hexdigest()


class FenceStore:
    """Append-only HMAC-chained fencing log with a comparable chain tip."""

    def __init__(self, path, secret):
        if not isinstance(path, (str, os.PathLike)):
            raise ValueError('Fence path required')
        path = os.fspath(path)
        if not os.path.isabs(path):
            raise ValueError('Fence path must be absolute')
        if not isinstance(secret, bytes) or len(secret) < 32:
            raise ValueError('Fence secret must be at least 32 bytes')
        self.path = path
        self._key = hmac.new(secret, _DOMAIN + b'key', hashlib.sha256).digest()

    def _lock_path(self):
        return self.path + '.lock'

    def _read_tail(self):
        """Return the last record dict, or None for a missing/empty file."""
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except FileNotFoundError:
            return None
        try:
            size = os.fstat(fd).st_size
            if size == 0:
                return None
            if size > (1 << 30):
                # Demo-scale bound: a single record line is <= _LINE_MAX; only
                # the tail is ever needed here, but refuse absurd files.
                raise ValueError('Fence store is implausibly large')
            os.lseek(fd, max(0, size - _LINE_MAX), os.SEEK_SET)
            chunk = os.read(fd, min(size, _LINE_MAX))
        finally:
            os.close(fd)
        lines = [line for line in chunk.split(b'\n') if line.strip()]
        if not lines:
            return None
        try:
            record = json.loads(lines[-1].decode('utf-8'))
        except (ValueError, UnicodeError):
            raise ValueError('Fence store tail is invalid') from None
        if (type(record) is not dict or set(record) != {'epoch', 'prev', 'reason', 'time', 'mac'} or
                type(record['epoch']) is not int or isinstance(record['epoch'], bool) or record['epoch'] < 0 or
                type(record['prev']) is not str or len(record['prev']) != 64 or
                type(record['reason']) is not str or not record['reason'] or len(record['reason']) > 64 or
                type(record['time']) not in (int, float) or isinstance(record['time'], bool) or
                type(record['mac']) is not str or len(record['mac']) != 64):
            raise ValueError('Fence store tail is invalid')
        expect = _mac(self._key, record['epoch'], record['prev'], record['reason'], record['time'])
        if not hmac.compare_digest(expect, record['mac']):
            raise ValueError('Fence store authentication failed')
        return record

    def tip(self):
        """Current chain tip; genesis for a missing/empty store.

        A missing or empty file yields the genesis tip so that a bound store
        whose fence file was deleted or truncated fails the database-vs-fence
        comparison instead of silently passing.
        """
        record = self._read_tail()
        if record is None:
            return _ZERO
        return _tip_of(record['prev'], record['mac'])

    def status(self):
        """Return {'epoch': int, 'tip': str} without validating the chain."""
        record = self._read_tail()
        if record is None:
            return {'epoch': -1, 'tip': _ZERO}
        return {'epoch': record['epoch'], 'tip': _tip_of(record['prev'], record['mac'])}

    def verify(self):
        """Walk the entire chain; raise ValueError on any break."""
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except FileNotFoundError:
            return _ZERO
        try:
            raw = bytearray()
            while True:
                chunk = os.read(fd, 1 << 20)
                if not chunk:
                    break
                raw += chunk
                if len(raw) > (512 << 20):
                    raise ValueError('Fence store is implausibly large')
        finally:
            os.close(fd)
        prev, epoch = _ZERO, 0
        for line in bytes(raw).split(b'\n'):
            if not line.strip():
                continue
            try:
                record = json.loads(line.decode('utf-8'))
            except (ValueError, UnicodeError):
                raise ValueError('Fence store record is invalid') from None
            if (type(record) is not dict or set(record) != {'epoch', 'prev', 'reason', 'time', 'mac'} or
                    record['epoch'] != epoch or record['prev'] != prev or
                    type(record['reason']) is not str or not record['reason'] or len(record['reason']) > 64 or
                    type(record['time']) not in (int, float) or isinstance(record['time'], bool)):
                raise ValueError('Fence store chain is invalid')
            expect = _mac(self._key, record['epoch'], record['prev'], record['reason'], record['time'])
            if type(record['mac']) is not str or not hmac.compare_digest(expect, record['mac']):
                raise ValueError('Fence store authentication failed')
            prev = _tip_of(record['prev'], record['mac'])
            epoch += 1
        return prev

    def _append_locked(self, reason):
        if type(reason) is not str or not reason or len(reason) > 64:
            raise ValueError('Fence reason required')
        record = self._read_tail()
        if record is None:
            epoch, prev = 0, _ZERO
        else:
            epoch, prev = record['epoch'] + 1, _tip_of(record['prev'], record['mac'])
        stamp = time.time()
        mac = _mac(self._key, epoch, prev, reason, stamp)
        line = (json.dumps({'epoch': epoch, 'prev': prev, 'reason': reason,
                            'time': stamp, 'mac': mac},
                           sort_keys=True, separators=(',', ':')) + '\n').encode('utf-8')
        if len(line) > _LINE_MAX:
            raise ValueError('Fence record is too large')
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC
        fd = os.open(self.path, flags, 0o600)
        try:
            os.write(fd, line)
            os.fsync(fd)
        finally:
            os.close(fd)
        return _tip_of(prev, mac)

    def append(self, reason):
        """Append one record under an inter-process lock; return the new tip."""
        lock_fd = os.open(self._lock_path(), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            return self._append_locked(reason)
        finally:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(lock_fd)

    def advance(self, reason):
        """Explicit operator fencing action; identical durable semantics."""
        return self.append(reason)
