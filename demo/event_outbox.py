"""Optional local SQLite outbox for fixed, non-sensitive decision events.

This is not integrated atomically with rate-limit decisions or external effects.
It cannot guarantee complete audit logs or exactly-once delivery. Hosts must
explicitly create and use it, protect its directory, and handle every error.
"""
from contextlib import suppress
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat

from engine import DEFAULT_MESSAGES

_DECISIONS = frozenset(('allow', 'invalid', 'challenge', 'rate_limited', 'capacity_exceeded', 'storage_error', 'unexpected'))
_RELATIONS = frozenset(('new', 'related', 'below_threshold', 'inconclusive'))
_HEX = re.compile(r'[0-9a-f]{32}\Z', re.ASCII)
_SCHEMA = {
    'outbox_config': 'CREATE TABLE outbox_config (schema_version INTEGER NOT NULL, max_pending INTEGER NOT NULL)',
    'outbox_events': 'CREATE TABLE outbox_events (seq INTEGER PRIMARY KEY, event_id TEXT NOT NULL UNIQUE, receipt TEXT NOT NULL, payload TEXT NOT NULL)',
    'sqlite_autoindex_outbox_events_1': None,
}


class OutboxUnavailable(Exception):
    """A sanitized storage failure; after commit, the outcome may be ambiguous."""


class OutboxFull(Exception):
    """The bounded queue rejected the event without intentionally deleting data."""


def _id(value):
    if type(value) is not str or not _HEX.fullmatch(value):
        raise ValueError('Invalid event identifier')
    return value


def _encode(event):
    # No raw signals, IPs, arbitrary text, tokens, account names or timestamps.
    if type(event) is not dict or set(event) != {'schema', 'decision', 'reason', 'relation'}:
        raise ValueError('Invalid event')
    if (type(event['schema']) is not int or event['schema'] != 1 or
            type(event['decision']) is not str or event['decision'] not in _DECISIONS or
            (event['reason'] is not None and (type(event['reason']) is not str or event['reason'] not in DEFAULT_MESSAGES)) or
            (event['relation'] is not None and (type(event['relation']) is not str or event['relation'] not in _RELATIONS))):
        raise ValueError('Invalid event')
    return json.dumps(event, sort_keys=True, separators=(',', ':'), ensure_ascii=True)


class SQLiteEventOutbox:
    """One-host, bounded SQLite queue for explicitly accepted events.

    create-new is explicit and exclusive; the default opens an existing queue.
    The host manages event IDs, sends, retry, idempotency and acknowledgement.
    """
    def __init__(self, path, *, max_pending, open_mode='open-existing'):
        if type(max_pending) is not int or not 1 <= max_pending <= 100000:
            raise ValueError('Invalid outbox capacity')
        if open_mode not in ('create-new', 'open-existing'):
            raise ValueError('Invalid outbox open mode')
        if not path or str(path) == ':memory:':
            raise ValueError('Outbox requires a file path')
        self.path = Path(path).absolute()
        self.max_pending = max_pending
        try:
            self._check_parent()
            if open_mode == 'create-new':
                if any(os.path.lexists(str(self.path) + suffix) for suffix in ('-wal', '-shm', '-journal')):
                    raise OutboxUnavailable('Outbox sidecars exist')
                flags = os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_CREAT | os.O_EXCL
            else:
                flags = os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW
            fd = os.open(self.path, flags, 0o600)
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o077:
                    raise OutboxUnavailable('Outbox file must be private')
                self._identity = (st.st_dev, st.st_ino)
            finally:
                os.close(fd)
            con = self._connect()
            try:
                if open_mode == 'create-new':
                    if con.execute('PRAGMA journal_mode=WAL').fetchone() != ('wal',):
                        raise OutboxUnavailable('Outbox WAL unavailable')
                con.execute('BEGIN IMMEDIATE')
                if open_mode == 'create-new':
                    objects = con.execute('SELECT name FROM sqlite_master').fetchall()
                    if objects:
                        raise OutboxUnavailable('Outbox is not empty')
                    con.execute(_SCHEMA['outbox_config'])
                    con.execute(_SCHEMA['outbox_events'])
                    con.execute('INSERT INTO outbox_config VALUES (?,?)', (1, max_pending))
                self._check_schema(con)
                con.commit()
            except BaseException:
                with suppress(Exception): con.rollback()
                raise
            finally:
                con.close()
        except (OSError, sqlite3.Error):
            raise OutboxUnavailable('Outbox storage unavailable') from None

    def _check_parent(self):
        try:
            parent = os.stat(self.path.parent, follow_symlinks=False)
            if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.geteuid() or parent.st_mode & 0o077:
                raise OutboxUnavailable('Outbox directory must be private')
        except OSError:
            raise OutboxUnavailable('Outbox storage unavailable') from None

    def _check_file(self):
        self._check_parent()
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                st = os.fstat(fd)
                if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o077 or
                        (st.st_dev, st.st_ino) != self._identity):
                    raise OutboxUnavailable('Outbox file changed')
            finally:
                os.close(fd)
        except OSError:
            raise OutboxUnavailable('Outbox storage unavailable') from None

    def _connect(self):
        self._check_file()
        con = sqlite3.connect(self.path.as_uri() + '?mode=rw', uri=True, timeout=5, isolation_level=None)
        try:
            self._check_file()
            con.execute('PRAGMA synchronous=FULL')
            con.execute('PRAGMA busy_timeout=5000')
            con.execute('PRAGMA trusted_schema=OFF')
            return con
        except BaseException:
            with suppress(Exception): con.close()
            raise

    def _check_schema(self, con):
        self._check_file()
        objects = {name: sql for name, sql in con.execute('SELECT name, sql FROM sqlite_master LIMIT 8')}
        if objects != _SCHEMA:
            raise OutboxUnavailable('Outbox schema changed')
        rows = con.execute('SELECT schema_version, max_pending FROM outbox_config LIMIT 2').fetchall()
        if (len(rows) != 1 or type(rows[0][0]) is not int or type(rows[0][1]) is not int or
                rows[0] != (1, self.max_pending)):
            raise OutboxUnavailable('Outbox configuration changed')
        if con.execute('PRAGMA journal_mode').fetchone() != ('wal',):
            raise OutboxUnavailable('Outbox WAL unavailable')

    def enqueue(self, event_id, event):
        """Persist one event or return its existing receipt if still pending.

        A commit exception is ambiguous. Reuse the same ID when retrying; the
        host must ensure IDs are not reused for unrelated events, even after ack.
        """
        event_id = _id(event_id)
        payload = _encode(event)
        try:
            con = self._connect()
            try:
                con.execute('BEGIN IMMEDIATE')
                self._check_schema(con)
                row = con.execute('SELECT receipt,payload FROM outbox_events WHERE event_id=?', (event_id,)).fetchone()
                if row:
                    if row[1] != payload:
                        raise ValueError('Event identifier conflict')
                    try:
                        receipt = _id(row[0])
                    except ValueError:
                        raise OutboxUnavailable('Outbox event is invalid') from None
                else:
                    if con.execute('SELECT count(*) FROM outbox_events').fetchone()[0] >= self.max_pending:
                        raise OutboxFull('Outbox capacity reached')
                    receipt = secrets.token_hex(16)
                    con.execute('INSERT INTO outbox_events(event_id,receipt,payload) VALUES (?,?,?)', (event_id, receipt, payload))
                con.commit()
                return receipt
            except BaseException:
                with suppress(Exception): con.rollback()
                raise
            finally:
                con.close()
        except (OSError, sqlite3.Error):
            raise OutboxUnavailable('Outbox storage unavailable') from None

    def peek(self, *, limit=100):
        """Read a bounded oldest-first batch; items remain until acknowledged."""
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError('Invalid batch limit')
        try:
            con = self._connect()
            try:
                con.execute('BEGIN')
                self._check_schema(con)
                rows = con.execute('SELECT event_id,receipt,payload FROM outbox_events ORDER BY seq LIMIT ?', (limit,)).fetchall()
                batch = []
                for event_id, receipt, payload in rows:
                    try:
                        _id(event_id); _id(receipt)
                        if type(payload) is not str or len(payload) > 1024:
                            raise ValueError()
                        event = json.loads(payload)
                        if _encode(event) != payload:
                            raise ValueError()
                    except (ValueError, TypeError, RecursionError):
                        raise OutboxUnavailable('Outbox event is invalid') from None
                    batch.append({'event_id': event_id, 'receipt': receipt, 'event': event})
                con.commit()
                return batch
            except BaseException:
                with suppress(Exception): con.rollback()
                raise
            finally:
                con.close()
        except (OSError, sqlite3.Error):
            raise OutboxUnavailable('Outbox storage unavailable') from None

    def ack(self, event_id, receipt):
        """Remove only the matching queued instance after durable receiver ack."""
        event_id, receipt = _id(event_id), _id(receipt)
        try:
            con = self._connect()
            try:
                con.execute('BEGIN IMMEDIATE')
                self._check_schema(con)
                removed = con.execute('DELETE FROM outbox_events WHERE event_id=? AND receipt=?', (event_id, receipt)).rowcount
                con.commit()
                return removed == 1
            except BaseException:
                with suppress(Exception): con.rollback()
                raise
            finally:
                con.close()
        except (OSError, sqlite3.Error):
            raise OutboxUnavailable('Outbox storage unavailable') from None
