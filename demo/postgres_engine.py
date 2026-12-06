"""Experimental shared PostgreSQL adapter for the Python policy prototype.

This is NOT a production backend: it requires a single, correctly fenced and
non-rollbackable PostgreSQL primary, trusted DB and operators, authenticated
transport and coordinated clocks. It has no failover, migrations, safe restore
or distributed business-operation transaction. See Docs/Research/PostgreSQL-Engine.md.
"""
import copy
import math
import sqlite3
import threading
import time

from engine import Engine, policy
from replay import MemoryReplay, SQLiteReplay
from sqlite_engine import SQLiteEngine, persistent_checks

_SCHEMA = 'archx_experimental_v1'
_DDL = (
    'CREATE TABLE guard (id INTEGER PRIMARY KEY CHECK (id = 1), last_time DOUBLE PRECISION)',
    'CREATE TABLE meta (name TEXT PRIMARY KEY, value TEXT NOT NULL)',
    'CREATE TABLE windows (key TEXT PRIMARY KEY, start DOUBLE PRECISION NOT NULL, count BIGINT NOT NULL)',
    'CREATE INDEX windows_start ON windows(start)',
    'CREATE TABLE observations (id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY, expires DOUBLE PRECISION NOT NULL, fingerprint TEXT NOT NULL UNIQUE)',
    'CREATE INDEX observations_expires ON observations(expires)',
    'CREATE TABLE signals (observation_id BIGINT NOT NULL REFERENCES observations(id) ON DELETE CASCADE, name TEXT NOT NULL, token TEXT NOT NULL, PRIMARY KEY (observation_id, name))',
    'CREATE INDEX signals_lookup ON signals(name, token, observation_id)',
    'CREATE INDEX signals_by_name ON signals(name, observation_id)',
    'CREATE TABLE replay_challenges_v1 (token TEXT PRIMARY KEY, peer TEXT NOT NULL, expires DOUBLE PRECISION NOT NULL)',
    'CREATE INDEX replay_challenges_expiry ON replay_challenges_v1(expires)',
    'CREATE INDEX replay_challenges_peer ON replay_challenges_v1(peer)',
)


def _settings(secret, settings, max_entries, ttl, capacity, per_peer):
    if not isinstance(secret, bytes) or len(secret) < 32:
        raise ValueError('Persistent secret must be at least 32 bytes')
    if not isinstance(settings, dict) or not isinstance(settings.get('name'), str):
        raise ValueError('Canonical policy required')
    normalized = policy(settings['name'], {k: v for k, v in settings.items() if k != 'name'})
    if normalized != settings:
        raise ValueError('Canonical policy required')
    if type(max_entries) is not int or not 1 <= max_entries <= 1000000:
        raise ValueError('Invalid capacity')
    if type(ttl) is not int or not 1 <= ttl <= 300:
        raise ValueError('Invalid replay TTL')
    if type(capacity) is not int or type(per_peer) is not int or not 1 <= per_peer <= capacity <= 1000000:
        raise ValueError('Invalid replay capacity')
    checks = persistent_checks(secret, settings)
    checks['schema'] = 'postgres-experimental-v1'
    checks.update(max_entries=str(max_entries), replay_ttl=str(ttl),
                  replay_capacity=str(capacity), replay_per_peer=str(per_peer))
    return checks


def initialize(connect, secret, settings, *, max_entries=10000, ttl=120, capacity=10000, per_peer=5):
    """Explicitly create a fresh dedicated schema; never repair or overwrite one.

    The caller must supply a connection factory using a dedicated trusted DB.
    A failed commit is ambiguous: inspect out-of-band before trying again.
    """
    checks = _settings(secret, settings, max_entries, ttl, capacity, per_peer)
    con = None
    try:
        con = connect()
        if getattr(con, 'autocommit', None) is not False or getattr(getattr(con, 'info', None), 'transaction_status', None) != 0:
            raise ValueError('A fresh transactional connection is required')
        con.execute("SET LOCAL synchronous_commit = 'on'")
        con.execute('CREATE SCHEMA ' + _SCHEMA)
        con.execute('SET LOCAL search_path TO ' + _SCHEMA)
        for statement in _DDL:
            con.execute(statement)
        con.execute('INSERT INTO guard(id, last_time) VALUES (1, NULL)')
        with con.cursor() as cur:
            cur.executemany('INSERT INTO meta(name,value) VALUES (%s,%s)', list(checks.items()))
        con.commit()
    except Exception:
        if con is not None:
            try: con.rollback()
            except Exception: pass
        raise sqlite3.DatabaseError('Experimental PostgreSQL initialization unavailable') from None
    finally:
        if con is not None:
            try: con.close()
            except Exception: pass


class _Inserted:
    def __init__(self, value):
        self.lastrowid = value


class _Connection:
    """Restricted translation of the policy engine's fixed internal SQL only."""
    def __init__(self, raw, local):
        self.raw, self.local = raw, local

    def execute(self, sql, params=()):
        try:
            statement = sql.replace('?', '%s')
            identity = statement.startswith('INSERT INTO observations(expires, fingerprint) VALUES')
            if identity: statement += ' RETURNING id'
            cur = self.raw.execute(statement, params)
            if identity:
                return _Inserted(cur.fetchone()[0])
            return cur
        except Exception:
            raise sqlite3.DatabaseError('Experimental PostgreSQL storage unavailable') from None

    def executemany(self, sql, params):
        try:
            cur = self.raw.cursor()
            cur.executemany(sql.replace('?', '%s'), params)
            return cur
        except Exception:
            raise sqlite3.DatabaseError('Experimental PostgreSQL storage unavailable') from None

    def commit(self):
        try: self.raw.commit()
        except Exception: raise sqlite3.DatabaseError('Experimental PostgreSQL commit unavailable') from None

    def rollback(self):
        try: self.raw.rollback()
        except Exception: pass

    def close(self):
        if hasattr(self.local, 'now'): del self.local.now
        try: self.raw.close()
        except Exception: pass


class PostgresEngine(Engine):
    """Reuse the real SQLite policy operations under a PostgreSQL row lock.

    Each operation obtains a fresh connection and locks one guard row. This
    intentionally serializes the entire store. Policy preparation outside the
    transaction uses the application host clock; state expiry uses DB time
    sampled after locking. Operators must keep all host and database clocks in
    sync. The reused SQLite methods use only the fixed translated SQL above.
    """
    _prune_windows = SQLiteEngine._prune_windows
    _prune_observations = SQLiteEngine._prune_observations
    _charge = SQLiteEngine._charge
    check = SQLiteEngine.check
    reject_malformed = SQLiteEngine.reject_malformed
    reset_ip_window = SQLiteEngine.reset_ip_window
    cleanup_expired = SQLiteEngine.cleanup_expired

    def _storage_error(self, exc=None):
        # Do not misclassify PostgreSQL errors as SQLite metrics or expose text.
        return Engine._storage_error(self)

    def __init__(self, connect, settings, secret, *, max_entries=10000, ttl=120,
                 capacity=10000, per_peer=5, geo=None, metrics=None):
        if not callable(connect): raise ValueError('Connection factory required')
        self._checks = _settings(secret, settings, max_entries, ttl, capacity, per_peer)
        self._factory = connect
        self._local = threading.local()
        Engine.__init__(self, settings=copy.deepcopy(settings), secret=secret, geo=geo,
                        max_entries=max_entries, metrics=metrics,
                        clock=lambda: getattr(self._local, 'now', time.time()))
        self.ttl, self.replay_capacity, self.replay_per_peer = ttl, capacity, per_peer
        # Opening never provisions, repairs or changes state.
        con = self.connect()
        try:
            self._begin_writer(con)
            con.rollback()
        finally:
            con.close()

    def connect(self):
        raw = None
        try:
            raw = self._factory()
            if getattr(raw, 'autocommit', None) is not False or getattr(getattr(raw, 'info', None), 'transaction_status', None) != 0:
                raise ValueError('A fresh transactional connection is required')
            raw.execute("SET LOCAL synchronous_commit = 'on'")
            raw.execute("SET LOCAL lock_timeout = '2s'")
            raw.execute("SET LOCAL statement_timeout = '5s'")
            raw.execute('SET LOCAL search_path TO ' + _SCHEMA)
            return _Connection(raw, self._local)
        except Exception:
            if raw is not None:
                try: raw.close()
                except Exception: pass
            raise sqlite3.DatabaseError('Experimental PostgreSQL storage unavailable') from None

    def _begin_writer(self, con):
        started = time.perf_counter()
        try:
            guard = con.execute('SELECT last_time FROM guard WHERE id=? FOR UPDATE', (1,)).fetchone()
        finally:
            self._record_wait(started)
        if guard is None:
            raise sqlite3.DatabaseError('Experimental PostgreSQL state unavailable')
        try:
            current = _settings(self.secret, self.settings, self.max_entries, self.ttl,
                                self.replay_capacity, self.replay_per_peer)
        except (ValueError, TypeError, KeyError):
            raise sqlite3.DatabaseError('Experimental PostgreSQL metadata mismatch') from None
        if current != self._checks or dict(con.execute('SELECT name,value FROM meta').fetchall()) != self._checks:
            raise sqlite3.DatabaseError('Experimental PostgreSQL metadata mismatch')
        now = con.execute('SELECT EXTRACT(EPOCH FROM clock_timestamp())::double precision').fetchone()[0]
        last = guard[0]
        if (type(now) is not float or not math.isfinite(now) or now <= 0 or
                (last is not None and (not math.isfinite(last) or now < last))):
            raise sqlite3.DatabaseError('Experimental PostgreSQL clock unavailable')
        con.execute('UPDATE guard SET last_time=? WHERE id=?', (now, 1))
        self._local.now = now


class PostgresReplay(SQLiteReplay):
    """Shared replay state with the same single-row serialization as the gate."""
    def __init__(self, engine):
        if type(engine) is not PostgresEngine:
            raise ValueError('Experimental PostgreSQL engine required')
        MemoryReplay.__init__(self, engine.secret, engine.clock, ttl=engine.ttl,
                              capacity=engine.replay_capacity, per_peer=engine.replay_per_peer)
        self.engine = engine

    def _begin_writer(self, con):
        self.engine._begin_writer(con)
        if self.secret != self.engine.secret:
            raise sqlite3.DatabaseError('Experimental PostgreSQL secret changed')
