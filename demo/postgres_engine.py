"""Experimental shared PostgreSQL adapter for the Python policy prototype.

This is NOT a production backend: it requires a single, correctly fenced and
non-rollbackable PostgreSQL primary, trusted DB and operators, authenticated
transport and coordinated clocks. The optional independent fence
(demo/fence.py) refuses restored, cloned or rolled-back state; it is not a
failover or distributed-consensus mechanism. It has narrow experimental
policy/schema transitions but no safe failover, general restore or
distributed business-operation transaction. See Docs/Research/PostgreSQL-Engine.md.
"""
import copy
import hashlib
import json
import math
import queue
import secrets
import sqlite3
import threading
import time
import weakref

from engine import Engine, CLEANUP_BUDGET, StateClockUnavailable, policy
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


def _settings(secret, settings, max_entries, ttl, capacity, per_peer, schema_version=1):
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
    if type(schema_version) is not int or schema_version not in (1, 2):
        raise ValueError('Unsupported experimental PostgreSQL schema version')
    checks = persistent_checks(secret, settings)
    checks['schema'] = 'postgres-experimental-v' + str(schema_version)
    checks.update(max_entries=str(max_entries), replay_ttl=str(ttl),
                  replay_capacity=str(capacity), replay_per_peer=str(per_peer))
    return checks


def _validated_database_identity(recovery, system, walfile):
    if recovery is not False:
        raise sqlite3.DatabaseError('Experimental PostgreSQL primary required')
    if (type(system) is not str or not system.isascii() or not system.isdecimal() or
            not 1 <= len(system) <= 24 or type(walfile) is not str or len(walfile) != 24 or
            any(c not in '0123456789ABCDEF' for c in walfile)):
        raise sqlite3.DatabaseError('Experimental PostgreSQL identity unavailable')
    return system, walfile[:8]


def _database_identity(con):
    """Recognize one cluster/timeline; the independent fence is demo/fence.py."""
    row = con.execute('SELECT pg_is_in_recovery(), '
                      '(SELECT system_identifier::text FROM pg_control_system()), '
                      'pg_walfile_name(pg_current_wal_lsn())').fetchone()
    return _validated_database_identity(*row)


def _new_generation(previous=None):
    value = secrets.token_hex(32)
    if (type(value) is not str or len(value) != 64 or
            any(c not in '0123456789abcdef' for c in value) or value == previous):
        raise ValueError('Fresh policy generation unavailable')
    return value


def initialize(connect, secret, settings, *, max_entries=10000, ttl=120, capacity=10000, per_peer=5, schema_version=1):
    """Explicitly create a fresh dedicated schema; never repair or overwrite one.

    The caller must supply a connection factory using a dedicated trusted DB.
    A failed commit is ambiguous: inspect out-of-band before trying again.
    """
    checks = _settings(secret, settings, max_entries, ttl, capacity, per_peer, schema_version)
    checks['generation'] = _new_generation()
    con = None
    try:
        con = connect()
        if getattr(con, 'autocommit', None) is not False or getattr(getattr(con, 'info', None), 'transaction_status', None) != 0:
            raise ValueError('A fresh transactional connection is required')
        con.execute("SET LOCAL synchronous_commit = 'on'")
        system, timeline = _database_identity(con)
        checks.update(cluster_system=system, cluster_timeline=timeline)
        con.execute('CREATE SCHEMA ' + _SCHEMA)
        con.execute('SET LOCAL search_path TO ' + _SCHEMA)
        for statement in _DDL:
            con.execute(statement)
        if schema_version == 2:
            con.execute('ALTER TABLE windows ADD CONSTRAINT windows_count_nonnegative CHECK (count >= 0)')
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


def _storage_unavailable(exc):
    """The fixed sanitized storage failure, marking client-side session loss.

    A session lost before the server reported an error (no SQLSTATE) carries
    no server decision: nothing committed, so a check may retry it once on a
    fresh connection. Server-reported errors keep the plain marker and stay
    fail-closed. The attribute never reaches clients; the message is fixed.
    """
    err = sqlite3.DatabaseError('Experimental PostgreSQL storage unavailable')
    if getattr(exc, 'session_lost', False) or (
            type(exc).__name__ in ('OperationalError', 'InterfaceError') and
            getattr(exc, 'sqlstate', None) is None):
        err.session_lost = True
    return err


def _rollback_quiet(con):
    """Roll back without letting a dead session mask the original error."""
    try:
        con.rollback()
    except Exception:
        pass


class _Connection:
    """Restricted translation of the policy engine's fixed internal SQL only."""
    def __init__(self, raw, local, before_commit=None):
        self.raw, self.local = raw, local
        self.before_commit = before_commit
        self.in_write = False

    def execute(self, sql, params=()):
        try:
            statement = sql.replace('?', '%s')
            identity = statement.startswith('INSERT INTO observations(expires, fingerprint) VALUES')
            if identity: statement += ' RETURNING id'
            cur = self.raw.execute(statement, params)
            if identity:
                return _Inserted(cur.fetchone()[0])
            return cur
        except Exception as exc:
            raise _storage_unavailable(exc) from None

    def executemany(self, sql, params):
        try:
            cur = self.raw.cursor()
            cur.executemany(sql.replace('?', '%s'), params)
            return cur
        except Exception:
            raise sqlite3.DatabaseError('Experimental PostgreSQL storage unavailable') from None

    def commit(self):
        # The independent fence record is appended BEFORE the database commit
        # so the fence can only ever be ahead of the database, never behind
        # it. A failure here rolls the database back and leaves the fence
        # ahead; the next operation then refuses until an explicit rebind.
        if self.before_commit is not None:
            try:
                self.before_commit(self)
            except Exception:
                raise sqlite3.DatabaseError('Experimental PostgreSQL fence unavailable') from None
        try: self.raw.commit()
        except Exception: raise sqlite3.DatabaseError('Experimental PostgreSQL commit unavailable') from None

    def rollback(self):
        try: self.raw.rollback()
        except Exception: pass

    def close(self):
        if hasattr(self.local, 'now'): del self.local.now
        try: self.raw.close()
        except Exception: pass


def validate_connection(raw):
    """Require a fresh, idle, transactional connection; apply no settings."""
    if getattr(raw, 'autocommit', None) is not False or getattr(getattr(raw, 'info', None), 'transaction_status', None) != 0:
        raise ValueError('A fresh transactional connection is required')


# Per-transaction session limits. SET LOCAL values die at commit, so every
# transaction must begin with this batch: the statement-at-a-time paths send
# it through prepare_connection, and the pipelined check queues these exact
# statements at the front of its read pipeline.
_SESSION_SETUP = (
    "SET LOCAL synchronous_commit = 'on'",
    "SET LOCAL lock_timeout = '2s'",
    "SET LOCAL statement_timeout = '5s'",
    "SET LOCAL idle_in_transaction_session_timeout = '2s'",
    'SET LOCAL search_path TO ' + _SCHEMA,
)


def prepare_connection(raw):
    """Require a fresh transactional connection and apply fixed session limits.

    A client stalled between statements must not indefinitely hold the global
    guard. PostgreSQL terminates idle transactions and rolls them back;
    active statements use the separate timeouts. Slow clients can therefore
    fail closed. Never interpolate input. Raises ValueError when the
    connection is not fresh and transactional.
    """
    validate_connection(raw)
    raw.execute('; '.join(_SESSION_SETUP))


def _drain_pool(pool):
    """Close every idle pooled connection; used as a weakref finalizer."""
    while True:
        try:
            raw = pool.get_nowait()
        except queue.Empty:
            return
        try:
            raw.close()
        except Exception:
            pass


# One round trip of independent, read-only checks issued after the guard is
# locked. The clock sample is taken by the database after the lock wait.
_META_BATCH = ('SELECT (SELECT jsonb_object_agg(name,value) FROM meta), '
               'pg_is_in_recovery(), '
               '(SELECT system_identifier::text FROM pg_control_system()), '
               'pg_walfile_name(pg_current_wal_lsn()), '
               'EXTRACT(EPOCH FROM clock_timestamp())::double precision, '
               "(SELECT COALESCE(jsonb_agg(jsonb_build_array(contype, convalidated, "
               "pg_get_constraintdef(oid))), '[]'::jsonb) FROM pg_constraint "
               "WHERE conrelid = 'archx_experimental_v1.windows'::regclass "
               "AND conname = 'windows_count_nonnegative')")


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
    _charge_plan = SQLiteEngine._charge_plan
    reject_malformed = SQLiteEngine.reject_malformed
    reset_ip_window = SQLiteEngine.reset_ip_window
    cleanup_expired = SQLiteEngine.cleanup_expired

    def _storage_error(self, exc=None):
        # Do not misclassify PostgreSQL errors as SQLite metrics or expose text.
        return Engine._storage_error(self)

    def __init__(self, connect, settings, secret, *, max_entries=10000, ttl=120,
                 capacity=10000, per_peer=5, geo=None, metrics=None, schema_version=1,
                 fence=None):
        if not callable(connect): raise ValueError('Connection factory required')
        if fence is not None and not (callable(getattr(fence, 'tip', None)) and
                                      callable(getattr(fence, 'append', None))):
            raise ValueError('Fence store must expose tip() and append()')
        self._checks = _settings(secret, settings, max_entries, ttl, capacity, per_peer, schema_version)
        self.schema_version = schema_version
        self._generation = None
        self._identity = None
        self._fence = fence
        self._factory = connect
        self._local = threading.local()
        # Idle check connections wait here between requests; the finalizer
        # closes whatever is left when the engine itself is collected.
        self._pool = queue.Queue(maxsize=8)
        self._pool_finalizer = weakref.finalize(self, _drain_pool, self._pool)
        Engine.__init__(self, settings=copy.deepcopy(settings), secret=secret, geo=geo,
                        max_entries=max_entries, metrics=metrics,
                        clock=lambda: getattr(self._local, 'now', time.time()))
        self._clock_ref = self.clock
        self.ttl, self.replay_capacity, self.replay_per_peer = ttl, capacity, per_peer
        # Opening never provisions, repairs or changes state. The warm-up
        # probe skips fence enforcement so that constructing an engine never
        # binds or advances the fence; an unbound store refuses real work
        # until the operator runs rebind_fence.
        con = self.connect()
        try:
            self._begin_writer(con, _skip_fence=True)
            con.rollback()
        finally:
            con.close()

    def connect(self):
        raw = None
        try:
            raw = self._factory()
            prepare_connection(raw)
            return _Connection(raw, self._local,
                               before_commit=self._fence_commit if self._fence is not None else None)
        except Exception:
            if raw is not None:
                try: raw.close()
                except Exception: pass
            raise sqlite3.DatabaseError('Experimental PostgreSQL storage unavailable') from None

    def _connect_pooled(self):
        """Check out an idle pooled connection so the hot path pays no handshake.

        Only the pipelined check uses the pool; every other operation keeps
        the fresh-connection path. The pool is engine-level (not
        thread-local) so idle connections outlive worker threads instead of
        leaking with them, and checkout hands the raw connection to exactly
        one thread at a time. A pooled connection is revalidated exactly
        like a fresh one (idle, transactional), and its SET LOCAL batch is
        reissued at the front of each transaction's read pipeline because
        those settings die at commit. Any doubt discards the connection.
        """
        while True:
            try:
                raw = self._pool.get_nowait()
            except queue.Empty:
                break
            try:
                if getattr(raw, 'closed', True):
                    continue
                validate_connection(raw)
                return _Connection(raw, self._local,
                                   before_commit=self._fence_commit if self._fence is not None else None)
            except Exception:
                try: raw.close()
                except Exception: pass
        raw = None
        try:
            raw = self._factory()
            validate_connection(raw)
            return _Connection(raw, self._local,
                               before_commit=self._fence_commit if self._fence is not None else None)
        except Exception:
            if raw is not None:
                try: raw.close()
                except Exception: pass
            raise sqlite3.DatabaseError('Experimental PostgreSQL storage unavailable') from None

    def _release_connection(self, con):
        """Return a committed, idle connection to the pool for the next check."""
        raw = con.raw
        try:
            if (getattr(raw, 'closed', True) or
                    getattr(getattr(raw, 'info', None), 'transaction_status', None) != 0):
                raise ValueError('connection not idle after commit')
            if hasattr(self._local, 'now'):
                del self._local.now
            try:
                self._pool.put_nowait(raw)
            except queue.Full:
                raw.close()
        except Exception:
            try: raw.close()
            except Exception: pass
            if hasattr(self._local, 'now'):
                del self._local.now

    def _discard_connection(self, con):
        """Close a connection after a failed check; never pool doubt."""
        try:
            con.close()
        except Exception:
            pass

    def _fence_commit(self, con):
        """Append the independent fence record, then carry its tip in meta."""
        tip = self._fence.append('operation')
        cur = con.execute('UPDATE meta SET value=? WHERE name=?', (tip, 'fence_tip'))
        if cur.rowcount == 0:
            con.execute('INSERT INTO meta(name,value) VALUES(?,?)', ('fence_tip', tip))

    def _finish(self, con, upserts, tail=None):
        """Run the decided writes and commit (with fence) in one pipeline.

        Everything here is unconditional: the branch decision was already
        made from the read phase. A commit failure leaves the independent
        fence ahead of the database, which refuses until an explicit rebind.

        COMMIT travels as a statement in the same pipeline instead of
        through ``commit()``: psycopg's commit path issues its own sync
        first and would cost an extra round trip behind a relay. The fence
        record is appended before the COMMIT is queued, so it still lands
        on disk ahead of the database, and the post-pipeline ``raw.commit``
        only clears psycopg's client state — the server already reported
        the transaction idle, so it sends nothing.
        """
        # From here a failure may have committed; a check must never retry.
        con.in_write = True
        with con.raw.pipeline():
            for key, start, new_count in upserts:
                con.execute('INSERT INTO windows(key,start,count) VALUES(?,?,?) '
                            'ON CONFLICT(key) DO UPDATE SET count=excluded.count',
                            (key, start, new_count))
            if tail is not None:
                tail()
            if con.before_commit is not None:
                try:
                    con.before_commit(con)
                except Exception:
                    raise sqlite3.DatabaseError(
                        'Experimental PostgreSQL fence unavailable') from None
            con.execute('COMMIT')
        try:
            con.raw.commit()
        except Exception:
            raise sqlite3.DatabaseError(
                'Experimental PostgreSQL commit unavailable') from None

    def check(self, raw, peer, *, _ip_precharged=False):
        """Pipelined check: one read pipeline, one write pipeline, exact parity.

        The connection comes from the engine's small pool so the hot path
        pays no handshake. Every statement the decision depends on is queued
        into a single pipeline while the global guard is held (about one
        round trip), the SQLite branch logic then runs on the fetched
        results, a plain statement re-arms the idle-in-transaction kill so a
        stall between the phases is still bounded, and a second pipeline
        executes exactly the writes that decision requires and commits —
        carrying the independent fence record — in one more round trip.
        Branch semantics, messages and committed rows match the SQLite path
        statement for statement; only the round trips collapse, which is
        what a server behind a high-latency relay needs to stay below its
        offered load without growing the queue.
        """
        try:
            _, tokens, missing, zone, clock_status = self.prepare(raw, peer)
        except StateClockUnavailable as exc:
            return self._storage_error(exc)
        con = None
        # A pooled session can die between checks (a restart, a network drop)
        # while its metadata still validates as idle. Losing it before the
        # write phase commits nothing, so one retry on a fresh connection
        # restores the pre-pool behaviour where every check connected anew;
        # anything reported by the server, and any failure once the write
        # phase has begun (a lost commit response may have committed), keeps
        # failing closed without a retry.
        for attempt in (0, 1):
            try:
                con = self._connect_pooled()
                decision = self._checked(con, tokens, missing, zone, clock_status, _ip_precharged)
                break
            except Exception as exc:
                retry = (attempt == 0 and con is not None and
                         not con.in_write and getattr(exc, 'session_lost', False))
                if con is not None:
                    self._discard_connection(con)
                    con = None
                if not retry:
                    return self._storage_error(exc)
        self._release_connection(con)
        return decision

    def _checked(self, con, tokens, missing, zone, clock_status, _ip_precharged):
            """One guarded check on a checked-out connection.

            Every returned decision has already committed, fence record
            included; anything that raises has rolled back first.
            """
            try:
                key_limits = {}
                for name, value in tokens.items():
                    if _ip_precharged and name == 'ip': continue
                    key_limits[value] = min(key_limits.get(value, self._quota(name)), self._quota(name))
                window = self.settings['window_seconds']
                threshold = self.settings['min_matches']
                value_marks = ','.join('?' for _ in key_limits)
                name_marks = ','.join('?' for _ in tokens)
                predicates = ' OR '.join('(name=? AND token=?)' for _ in tokens)
                token_params = [x for pair in tokens.items() for x in pair]
                fingerprint = hashlib.sha256(
                    json.dumps(sorted(tokens.items()), separators=(',', ':')).encode()).hexdigest()
                started = time.perf_counter()
                with con.raw.pipeline():
                    # Reissue the per-transaction session limits first: they
                    # died with the pooled connection's previous commit, and
                    # lock_timeout must be active before the locking select.
                    for setup in _SESSION_SETUP:
                        con.execute(setup)
                    guard_cur = con.execute('SELECT last_time FROM guard WHERE id=? FOR UPDATE', (1,))
                    meta_cur = con.execute(_META_BATCH)
                    # The state time is only known after the meta batch is
                    # read, so the prune cutoffs use the database clock at
                    # execution instead of the sampled value. Both are
                    # clock_timestamp(), so ordering against later readers
                    # stays monotonic; the cutoff differs from the sampled
                    # time only by this pipeline's own duration. The guard
                    # timestamp update runs as a plain statement after the
                    # pipeline: PostgreSQL only re-arms the
                    # idle-in-transaction kill when a non-pipelined statement
                    # completes, and that kill must bound a stall between the
                    # read and write phases exactly as it bounded the old
                    # statement-at-a-time path.
                    prune_windows = con.execute('DELETE FROM windows WHERE key IN (SELECT key FROM windows '
                                                'WHERE start <= EXTRACT(EPOCH FROM clock_timestamp())::double precision - ? '
                                                'ORDER BY start LIMIT ?)', (window, CLEANUP_BUDGET))
                    more_windows = con.execute('SELECT 1 FROM windows WHERE start <= '
                                               'EXTRACT(EPOCH FROM clock_timestamp())::double precision - ? '
                                               'LIMIT 1', (window,))
                    prune_observations = con.execute('DELETE FROM observations WHERE id IN (SELECT id FROM observations '
                                                     'WHERE expires <= EXTRACT(EPOCH FROM clock_timestamp())::double precision '
                                                     'ORDER BY expires LIMIT ?)', (CLEANUP_BUDGET,))
                    more_observations = con.execute('SELECT 1 FROM observations WHERE expires <= '
                                                    'EXTRACT(EPOCH FROM clock_timestamp())::double precision '
                                                    'LIMIT 1')
                    charge_rows = con.execute(
                        f'SELECT key,start,count FROM windows WHERE key IN ({value_marks})',
                        list(key_limits)) if key_limits else None
                    window_count = con.execute('SELECT count(*) FROM windows') if key_limits else None
                    signal_rows = con.execute(
                        f'SELECT observation_id, name FROM signals WHERE {predicates} '
                        'ORDER BY observation_id', token_params)
                    any_observation = con.execute('SELECT 1 FROM observations LIMIT 1')
                    comparable = con.execute(
                        f'SELECT 1 FROM signals WHERE name IN ({name_marks}) '
                        'GROUP BY observation_id HAVING count(*) >= ? LIMIT 1',
                        [*tokens, threshold])
                    existing = con.execute('SELECT id FROM observations WHERE fingerprint=?',
                                           (fingerprint,))
                    observation_count = con.execute('SELECT count(*) FROM observations')
                    earliest = con.execute('SELECT min(expires) FROM observations')
                guard = guard_cur.fetchone()
                self._record_wait(started)
                row = meta_cur.fetchone()
                if guard is None:
                    raise sqlite3.DatabaseError('Experimental PostgreSQL state unavailable')
                con.execute('UPDATE guard SET last_time = '
                            'EXTRACT(EPOCH FROM clock_timestamp())::double precision '
                            'WHERE id=?', (1,))
                self._validate_begin(guard, row)
                now = self._state_time()
                # A row can expire between the prune DELETE and its probe
                # (the delete itself takes milliseconds), so a surviving row
                # alone never means the prune budget was exceeded: capacity
                # is reported only when the delete actually hit the budget
                # and rows still remain. A gap-born row is left for the next
                # check, whose prune removes it.
                if (prune_windows.rowcount >= CLEANUP_BUDGET and
                        more_windows.fetchone() is not None):
                    self._finish(con, [])
                    return self._cleanup_busy()
                cleanup_pending = (prune_observations.rowcount >= CLEANUP_BUDGET and
                                   more_observations.fetchone() is not None)
                if key_limits:
                    rows = {key: (start, count)
                            for key, start, count in charge_rows.fetchall()}
                    upserts, failure = self._charge_plan(
                        key_limits, now, None if _ip_precharged else tokens['ip'],
                        rows, window_count.fetchone()[0])
                else:
                    upserts, failure = [], None
                if failure is None:
                    failure = self.decision_before_matching(missing, zone, clock_status)
                if failure is None and cleanup_pending:
                    failure = self._cleanup_busy()
                if failure is not None:
                    self._finish(con, upserts)
                    return failure
                matches = {}
                for observation_id, name in signal_rows.fetchall():
                    matches.setdefault(observation_id, set()).add(name)
                best_set = max(matches.values(), key=len) if matches else set()
                best = [name for name in tokens if name in best_set]
                if len(best) >= threshold:
                    relation = 'related'
                elif any_observation.fetchone() is None:
                    relation = 'new'
                elif comparable.fetchone() is not None:
                    relation = 'below_threshold'
                else:
                    relation = 'inconclusive'
                expires = now + self.settings['history_seconds']
                row_id = existing.fetchone()
                if row_id:
                    def tail():
                        con.execute('UPDATE observations SET expires=? WHERE id=?',
                                    (expires, row_id[0]))
                    self._finish(con, upserts, tail)
                elif observation_count.fetchone()[0] >= self.max_entries:
                    self._finish(con, upserts)
                    return {'decision': 'capacity_exceeded',
                            'message': self.message('capacity_exceeded'),
                            'retry_after_seconds': max(1, math.ceil(earliest.fetchone()[0] - now)),
                            'relation': 'inconclusive'}
                else:
                    def tail():
                        inserted = con.execute(
                            'INSERT INTO observations(expires, fingerprint) VALUES(?,?)',
                            (expires, fingerprint))
                        con.executemany(
                            'INSERT INTO signals(observation_id,name,token) VALUES(?,?,?)',
                            [(inserted.lastrowid, name, token)
                             for name, token in tokens.items()])
                    self._finish(con, upserts, tail)
                return {'decision': 'allow', 'relation': relation, 'matched_signals': best,
                        'timezone': zone, 'clock': clock_status, 'retry_after_seconds': 0,
                        'warning': 'A relation is not proof of the same person; '
                                   'shared IPs can link unrelated users.'}
            except sqlite3.Error:
                _rollback_quiet(con)
                raise
            except StateClockUnavailable:
                _rollback_quiet(con)
                raise
            except Exception as exc:
                err = _storage_unavailable(exc)
                _rollback_quiet(con)
                raise err from None

    def _validate_begin(self, guard, row, *, _skip_fence=False):
        """Validate a just-locked guard row and meta batch; return state time.

        Shared by the statement-at-a-time writer path and the pipelined check
        path so both enforce identical checks in identical order. Nothing here
        mutates the database; callers own the transaction.
        """
        try:
            current = _settings(self.secret, self.settings, self.max_entries, self.ttl,
                                self.replay_capacity, self.replay_per_peer, self.schema_version)
        except (ValueError, TypeError, KeyError):
            raise sqlite3.DatabaseError('Experimental PostgreSQL metadata mismatch') from None
        metadata, recovery, system, walfile, now, constraints = row
        if not isinstance(metadata, dict):
            raise sqlite3.DatabaseError('Experimental PostgreSQL metadata unavailable')
        generation = metadata.pop('generation', None)
        recorded_identity = (metadata.pop('cluster_system', None), metadata.pop('cluster_timeline', None))
        fence_tip = metadata.pop('fence_tip', None)
        identity = _validated_database_identity(recovery, system, walfile)
        if (self.clock is not self._clock_ref or type(generation) is not str or len(generation) != 64 or
                any(c not in '0123456789abcdef' for c in generation) or
                (self._generation is not None and generation != self._generation) or
                (self._identity is not None and identity != self._identity) or identity != recorded_identity or
                current != self._checks or metadata != self._checks or
                constraints != ([] if self.schema_version == 1 else [['c', True, 'CHECK ((count >= 0))']])):
            raise sqlite3.DatabaseError('Experimental PostgreSQL metadata or primary timeline mismatch')
        # Independent fencing: the meta tip and the external fence chain tip
        # are two witnesses that must agree. A restored, rolled-back, cloned
        # or fence-less database disagrees and fails closed. Only the two
        # explicit operator functions may skip this, and they rewrite the
        # stored tip as their entire effect.
        if not _skip_fence:
            if fence_tip is not None and self._fence is None:
                raise sqlite3.DatabaseError('Experimental PostgreSQL fence mismatch')
            if self._fence is not None:
                if fence_tip is None:
                    raise sqlite3.DatabaseError('Experimental PostgreSQL fence unavailable')
                try:
                    live_tip = self._fence.tip()
                except (ValueError, OSError):
                    raise sqlite3.DatabaseError('Experimental PostgreSQL fence unavailable') from None
                if fence_tip != live_tip:
                    raise sqlite3.DatabaseError('Experimental PostgreSQL fence mismatch')
        self._generation, self._identity = generation, identity
        last = guard[0]
        if (type(now) is not float or not math.isfinite(now) or now <= 0 or
                (last is not None and (not math.isfinite(last) or now < last))):
            raise sqlite3.DatabaseError('Experimental PostgreSQL clock unavailable')
        self._local.now = now
        return now

    def _begin_writer(self, con, *, _skip_fence=False):
        started = time.perf_counter()
        try:
            guard = con.execute('SELECT last_time FROM guard WHERE id=? FOR UPDATE', (1,)).fetchone()
        finally:
            self._record_wait(started)
        if guard is None:
            raise sqlite3.DatabaseError('Experimental PostgreSQL state unavailable')
        # The meta read is deliberately issued AFTER acquiring the guard:
        # sampling clock_timestamp in the locking SELECT could happen before
        # the lock wait. Batch only independent, read-only checks into one
        # round trip.
        row = con.execute(_META_BATCH).fetchone()
        now = self._validate_begin(guard, row, _skip_fence=_skip_fence)
        con.execute('UPDATE guard SET last_time=? WHERE id=?', (now, 1))


def rebind_fence(engine):
    """Explicitly bind or resynchronize the independent fence tip.

    This is an operator action with two uses: binding a freshly fenced store
    before its first fenced operation, and accepting the current fence tip
    after an intentional state event (a restore, or a crash between the
    external fence append and the database commit). It runs one guarded
    transaction that skips only the fence comparison, then commits; the
    commit hook appends a fresh record and stores the resulting tip. It does
    not repair quota, history or replay rows and never runs implicitly.
    """
    if not isinstance(engine, PostgresEngine) or engine._fence is None:
        raise ValueError('Fenced PostgreSQL engine required')
    con = engine.connect()
    try:
        engine._begin_writer(con, _skip_fence=True)
        con.commit()
    except BaseException:
        con.rollback()
        raise
    finally:
        con.close()


def _validate_maintenance_relations(con):
    """Refuse missing or extra table-like objects during offline maintenance.

    This is a narrow inventory, not full schema attestation: it does not check
    triggers, functions, indexes, column definitions, or arbitrary changes.
    The database and operators must still be trusted and writers stopped.
    """
    rows = con.execute("SELECT c.relname, c.relkind FROM pg_catalog.pg_class c "
                       "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                       "WHERE n.nspname = 'archx_experimental_v1' "
                       "AND c.relkind IN ('r','p','v','m','f')").fetchall()
    expected = {('guard', 'r'), ('meta', 'r'), ('windows', 'r'),
                ('observations', 'r'), ('signals', 'r'), ('replay_challenges_v1', 'r')}
    if set(rows) != expected:
        raise sqlite3.DatabaseError('Experimental PostgreSQL maintenance schema mismatch')


def switch_policy(engine, target, *, allow_weakening=False):
    """Offline threshold migration without deleting quota, history or replay.

    All nodes must be stopped and drained for the rollout. Only the same narrow
    threshold fields as SQLite's prototype migration may change. Rollback to a
    weaker threshold requires explicit authorization and does not restore an old
    database. A commit error is ambiguous; keep all nodes stopped and inspect.
    """
    from policy_migration import _MUTABLE, _validated
    if type(engine) is not PostgresEngine or type(allow_weakening) is not bool:
        raise ValueError('PostgreSQL engine and explicit boolean authorization required')
    old, new = _validated(engine.settings), _validated(target)
    if any(old.get(k) != new.get(k) for k in (set(old) | set(new)) - _MUTABLE):
        raise ValueError('Only supported threshold changes are allowed')
    if not allow_weakening:
        if new['max_requests'] > old['max_requests']:
            raise ValueError('Default quota cannot increase')
        for key in ('ip_max_requests', 'device_max_requests'):
            if new.get(key, new['max_requests']) > old.get(key, old['max_requests']):
                raise ValueError('Effective quota cannot increase')
        if 'ip_challenge_after' in old and ('ip_challenge_after' not in new or
                                           new['ip_challenge_after'] > old['ip_challenge_after']):
            raise ValueError('IP challenge cannot be weakened')
    updated = _settings(engine.secret, new, engine.max_entries, engine.ttl,
                        engine.replay_capacity, engine.replay_per_peer, engine.schema_version)
    con = engine.connect()
    try:
        engine._begin_writer(con)
        _validate_maintenance_relations(con)
        generation = _new_generation(engine._generation)
        if con.execute('UPDATE meta SET value=? WHERE name=?', (updated['policy_check'], 'policy_check')).rowcount != 1:
            raise sqlite3.DatabaseError('Experimental PostgreSQL policy metadata missing')
        if con.execute('UPDATE meta SET value=? WHERE name=?', (generation, 'generation')).rowcount != 1:
            raise sqlite3.DatabaseError('Experimental PostgreSQL generation missing')
        expected = dict(updated, generation=generation, cluster_system=engine._identity[0],
                        cluster_timeline=engine._identity[1])
        if dict(con.execute('SELECT name,value FROM meta').fetchall()) != expected:
            raise sqlite3.DatabaseError('Experimental PostgreSQL metadata mismatch')
        _validate_maintenance_relations(con)
        con.commit()
    except BaseException:
        con.rollback()
        raise
    finally:
        con.close()


def switch_schema(engine, target_version):
    """Offline, transactional experimental v1<->v2 schema transition.

    V2 adds a validated non-negative quota-count constraint; neither direction
    deletes policy, windows, observations or replay. Stop and drain ALL writers,
    including older versions. Generation changes invalidate preexisting workers.
    This is not backup restoration or an independent failover fence. A failed
    COMMIT can be ambiguous and must be inspected while writers remain stopped.
    """
    if (type(engine) is not PostgresEngine or type(target_version) is not int or
            target_version not in (1, 2) or target_version == engine.schema_version):
        raise ValueError('Explicit supported source and different target schema required')
    updated = _settings(engine.secret, engine.settings, engine.max_entries, engine.ttl,
                        engine.replay_capacity, engine.replay_per_peer, target_version)
    con = engine.connect()
    try:
        engine._begin_writer(con)
        _validate_maintenance_relations(con)
        generation = _new_generation(engine._generation)
        if target_version == 2:
            con.execute('ALTER TABLE windows ADD CONSTRAINT windows_count_nonnegative CHECK (count >= 0)')
        else:
            con.execute('ALTER TABLE windows DROP CONSTRAINT windows_count_nonnegative')
        if con.execute('UPDATE meta SET value=? WHERE name=?', (updated['schema'], 'schema')).rowcount != 1:
            raise sqlite3.DatabaseError('Experimental PostgreSQL schema metadata missing')
        if con.execute('UPDATE meta SET value=? WHERE name=?', (generation, 'generation')).rowcount != 1:
            raise sqlite3.DatabaseError('Experimental PostgreSQL generation missing')
        expected = dict(updated, generation=generation, cluster_system=engine._identity[0],
                        cluster_timeline=engine._identity[1])
        if dict(con.execute('SELECT name,value FROM meta').fetchall()) != expected:
            raise sqlite3.DatabaseError('Experimental PostgreSQL metadata mismatch')
        _validate_maintenance_relations(con)
        con.commit()
    except BaseException:
        con.rollback()
        raise
    finally:
        con.close()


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
        if (self.secret != self.engine.secret or self.clock is not self.engine._clock_ref or
                type(self.ttl) is not int or self.ttl != self.engine.ttl or
                type(self.capacity) is not int or self.capacity != self.engine.replay_capacity or
                type(self.per_peer) is not int or self.per_peer != self.engine.replay_per_peer):
            raise sqlite3.DatabaseError('Experimental PostgreSQL replay configuration changed')
