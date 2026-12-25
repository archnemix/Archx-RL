"""Synthetic tests for the experimental shared policy/replay adapter.

Real database tests require an explicitly enabled disposable fixture. Never
point them at a real database: the tests delete and modify fixture state.
"""
import os
import multiprocessing
import json
import http.client
import socket
import subprocess
import random
import time
import contextlib
import io
import sqlite3
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'demo'), str(ROOT / 'tools')]
from engine import Engine, policy
from postgres_engine import PostgresEngine, PostgresReplay, initialize, switch_policy, switch_schema
from replay import ReplayUnavailable, SQLiteReplay
from service import RequestService
from signal_validation import synthetic_signal
from sqlite_engine import SQLiteEngine

SECRET = b'synthetic-postgres-adapter-key-at-least-32-bytes'
SETTINGS = policy(override={'max_requests': 5, 'history_seconds': 60})
BODY = {'signals': {'machine_id': synthetic_signal('machine_id', 'postgres-adapter')}}
PEER = '192.0.2.17'


def connect():
    if os.environ.get('ARCHX_ENABLE_POSTGRES_ENGINE') != '1':
        raise RuntimeError('isolated fixture opt-in required')
    import psycopg
    socket = os.environ.get('ARCHX_TEST_POSTGRES_SOCKET')
    if socket:
        # Optional local, temporary Unix-socket fixture for development.
        if not os.path.isabs(socket): raise ValueError('absolute fixture socket required')
        return psycopg.connect(host=socket, dbname='postgres', user='postgres', connect_timeout=3)
    port = int(os.environ.get('ARCHX_TEST_POSTGRES_PORT', '5432'))
    if not 1024 <= port <= 65535: raise ValueError('invalid fixture port')
    return psycopg.connect(host='127.0.0.1', port=port, user='archx_test',
                           password='synthetic-test-only', dbname='archx_test', connect_timeout=3)


def process_check(barrier, queue):
    engine = PostgresEngine(connect, SETTINGS, SECRET)
    barrier.wait(20)
    queue.put(engine.check(BODY, PEER)['decision'])


def http_node(queue):
    from http.server import ThreadingHTTPServer
    from server import Handler
    engine = PostgresEngine(connect, SETTINGS, SECRET)
    http = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    http.engine = engine
    http.replay = PostgresReplay(engine)
    http.sealed_key = bytes(range(32))  # public synthetic test key, not a deployment key
    queue.put(http.server_address[1])
    http.serve_forever()


def http_request(port, path, data=None):
    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=10)
    try:
        if data is None:
            connection.request('GET', path)
        else:
            connection.request('POST', path, json.dumps(data), {'Content-Type': 'application/json'})
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


class OfflineTests(unittest.TestCase):
    def test_validation_and_connection_errors_are_sanitized(self):
        def down(): raise RuntimeError('private-marker')
        with self.assertRaises(ValueError): initialize(down, b'weak', SETTINGS)
        with self.assertRaises(sqlite3.DatabaseError) as err: initialize(down, SECRET, SETTINGS)
        self.assertNotIn('private-marker', str(err.exception))
        with self.assertRaises(sqlite3.DatabaseError) as err: PostgresEngine(down, SETTINGS, SECRET)
        self.assertNotIn('private-marker', str(err.exception))
        for version in (0, 3, True, '2'):
            with self.subTest(version=version):
                with self.assertRaises(ValueError): initialize(down, SECRET, SETTINGS, schema_version=version)
                with self.assertRaises(ValueError): PostgresEngine(down, SETTINGS, SECRET, schema_version=version)


@unittest.skipUnless(os.environ.get('ARCHX_ENABLE_POSTGRES_ENGINE') == '1', 'isolated PostgreSQL fixture not enabled')
class DatabaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # This schema belongs solely to this disposable test database.
        with connect() as db: db.execute('DROP SCHEMA IF EXISTS archx_experimental_v1 CASCADE')
        initialize(connect, SECRET, SETTINGS)

    @classmethod
    def tearDownClass(cls):
        with connect() as db: db.execute('DROP SCHEMA IF EXISTS archx_experimental_v1 CASCADE')

    def setUp(self):
        with connect() as db: db.execute('DROP SCHEMA archx_experimental_v1 CASCADE')
        initialize(connect, SECRET, SETTINGS)
        self.engine = PostgresEngine(connect, SETTINGS, SECRET)

    def test_explicit_setup_and_mismatch_do_not_reset(self):
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')
        with self.assertRaises(sqlite3.DatabaseError): initialize(connect, SECRET, SETTINGS)
        with self.assertRaises(sqlite3.DatabaseError): PostgresEngine(connect, SETTINGS, b'x' * 32)
        with self.assertRaises(sqlite3.DatabaseError): PostgresEngine(connect, policy(), SECRET)
        with self.assertRaises(sqlite3.DatabaseError): PostgresEngine(connect, SETTINGS, SECRET, max_entries=100)
        self.assertEqual(PostgresEngine(connect, SETTINGS, SECRET).check(BODY, PEER)['relation'], 'related')
        with connect() as db:
            self.assertEqual(db.execute('SELECT max(count) FROM archx_experimental_v1.windows').fetchone()[0], 2)

    def test_cross_backend_trace_and_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            engines = [Engine(SETTINGS, SECRET), SQLiteEngine(Path(tmp) / 'db', SETTINGS, SECRET, open_mode='create-new'), self.engine]
            bodies = [BODY, BODY, {'signals': {'machine_id': synthetic_signal('machine_id', 'another')}}, BODY, BODY, BODY]
            traces = []
            for engine in engines:
                trace = []
                for body in bodies:
                    value = engine.check(body, PEER)
                    trace.append((value['decision'], value['relation'], value.get('matched_signals')))
                traces.append(trace)
            self.assertEqual(traces[0], traces[1])
            self.assertEqual(traces[1], traces[2])
        self.assertEqual(PostgresEngine(connect, SETTINGS, SECRET).check(BODY, PEER)['decision'], 'rate_limited')

    def test_seeded_cross_backend_policy_trace(self):
        randomizer = random.Random(713)
        with tempfile.TemporaryDirectory() as tmp:
            engines = [Engine(SETTINGS, SECRET), SQLiteEngine(Path(tmp) / 'db', SETTINGS, SECRET, open_mode='create-new'), self.engine]
            for _ in range(120):
                peer = '192.0.2.' + str(1 + randomizer.randrange(12))
                signal = synthetic_signal('machine_id', 'seeded-' + str(randomizer.randrange(16)))
                body = {'signals': {'machine_id': signal}}
                decisions = []
                for engine in engines:
                    value = engine.check(body, peer)
                    decisions.append((value['decision'], value['relation'], value.get('matched_signals')))
                self.assertEqual(decisions[0], decisions[1])
                self.assertEqual(decisions[1], decisions[2])

    def test_independent_engines_contend_on_same_buckets(self):
        engines = [PostgresEngine(connect, SETTINGS, SECRET) for _ in range(12)]
        with ThreadPoolExecutor(max_workers=12) as pool:
            decisions = list(pool.map(lambda engine: engine.check(BODY, PEER)['decision'], engines))
        self.assertEqual(decisions.count('allow'), 5)
        self.assertEqual(decisions.count('rate_limited'), 7)
        with connect() as db:
            self.assertEqual([r[0] for r in db.execute('SELECT count FROM archx_experimental_v1.windows ORDER BY count')], [12, 12])

    def test_independent_processes_share_quota(self):
        ctx = multiprocessing.get_context('spawn')
        barrier, queue = ctx.Barrier(10), ctx.Queue()
        processes = [ctx.Process(target=process_check, args=(barrier, queue)) for _ in range(10)]
        for process in processes: process.start()
        try:
            results = [queue.get(timeout=40) for _ in processes]
            for process in processes:
                process.join(15)
                self.assertEqual(process.exitcode, 0)
        finally:
            for process in processes:
                if process.is_alive(): process.terminate(); process.join(10)
            queue.close(); queue.join_thread()
        self.assertEqual(results.count('allow'), 5)
        self.assertEqual(results.count('rate_limited'), 5)

    def test_concurrent_policy_history_has_sequential_explanation(self):
        import ipaddress
        from itertools import permutations
        # Warm three charges, then race overlapping IP and device buckets. The
        # independent counter model charges all buckets even when limited.
        warm_peer = '192.0.2.41'
        values = [synthetic_signal('machine_id', 'history-' + str(i)) for i in range(3)]
        for _ in range(3):
            self.assertEqual(self.engine.check({'signals': {'machine_id': values[0]}}, warm_peer)['decision'], 'allow')
        calls = [(warm_peer, values[0]), (warm_peer, values[1]),
                 ('192.0.2.42', values[0]), ('192.0.2.42', values[2]),
                 ('192.0.2.43', values[1]), ('192.0.2.43', values[2])]
        barrier = threading.Barrier(len(calls))
        def invoke(call):
            peer, value = call
            barrier.wait(10)
            before = time.monotonic_ns()
            decision = self.engine.check({'signals': {'machine_id': value}}, peer)['decision']
            return before, time.monotonic_ns(), decision
        with ThreadPoolExecutor(max_workers=len(calls)) as pool:
            events = list(pool.map(invoke, calls))
        with connect() as db:
            rows = dict(db.execute('SELECT key,count FROM archx_experimental_v1.windows').fetchall())
        actual = {}
        for peer in set(p for p, _ in calls):
            actual[('ip', peer)] = rows.get(self.engine.ip_key(ipaddress.ip_address(peer)), 0)
        for value in values:
            actual[('device', value)] = rows.get(self.engine.token('machine_id', value), 0)
        initial = {('ip', warm_peer): 3, ('device', values[0]): 3}
        def valid(order):
            position = {index: i for i, index in enumerate(order)}
            for i, (start, end, _) in enumerate(events):
                for j, (other_start, _, _) in enumerate(events):
                    if i != j and end < other_start and position[i] > position[j]: return False
            state = dict(initial)
            for index in order:
                peer, value = calls[index]
                keys = (('ip', peer), ('device', value))
                for key in keys: state[key] = state.get(key, 0) + 1
                decision = 'rate_limited' if any(state[key] > 5 for key in keys) else 'allow'
                if decision != events[index][2]: return False
            return all(state.get(key, 0) == count for key, count in actual.items())
        self.assertTrue(any(valid(order) for order in permutations(range(len(calls)))),
                        'concurrent results did not match any real-time-compatible counter history')

    def test_schema_upgrade_restart_rollback_preserves_quota_and_replay(self):
        old = PostgresEngine(connect, SETTINGS, SECRET)
        replay = PostgresReplay(old)
        pending, used = replay.issue(PEER), replay.issue(PEER)
        self.assertTrue(replay.consume(used, PEER))
        self.assertEqual(old.check(BODY, PEER)['decision'], 'allow')
        self.assertEqual(old.check(BODY, PEER)['decision'], 'allow')
        switch_schema(self.engine, 2)
        self.assertEqual(old.check(BODY, PEER)['decision'], 'storage_error')
        with self.assertRaises(ReplayUnavailable): replay.consume(pending, PEER)
        with self.assertRaises(sqlite3.DatabaseError): PostgresEngine(connect, SETTINGS, SECRET)
        current = PostgresEngine(connect, SETTINGS, SECRET, schema_version=2)
        new_replay = PostgresReplay(current)
        self.assertFalse(new_replay.consume(used, PEER))
        self.assertTrue(new_replay.consume(pending, PEER))
        self.assertEqual(current.check(BODY, PEER)['decision'], 'allow')
        from psycopg.errors import CheckViolation
        with self.assertRaises(CheckViolation):
            with connect() as db:
                db.execute('UPDATE archx_experimental_v1.windows SET count=-1')
        switch_schema(current, 1)
        self.assertEqual(current.check(BODY, PEER)['decision'], 'storage_error')
        self.assertEqual(old.check(BODY, PEER)['decision'], 'storage_error')
        restored = PostgresEngine(connect, SETTINGS, SECRET)
        self.assertFalse(PostgresReplay(restored).consume(pending, PEER))
        self.assertEqual(restored.check(BODY, PEER)['decision'], 'allow')
        self.assertEqual(restored.check(BODY, PEER)['decision'], 'allow')
        self.assertEqual(restored.check(BODY, PEER)['decision'], 'rate_limited')

    def test_schema_v2_policy_transition_keeps_schema_and_quota(self):
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')
        switch_schema(self.engine, 2)
        current = PostgresEngine(connect, SETTINGS, SECRET, schema_version=2)
        tightened = policy(override={'max_requests': 2, 'history_seconds': 60})
        switch_policy(current, tightened)
        self.assertEqual(current.check(BODY, PEER)['decision'], 'storage_error')
        restarted = PostgresEngine(connect, tightened, SECRET, schema_version=2)
        self.assertEqual(restarted.check(BODY, PEER)['decision'], 'allow')
        self.assertEqual(restarted.check(BODY, PEER)['decision'], 'rate_limited')
        with self.assertRaises(sqlite3.DatabaseError): PostgresEngine(connect, tightened, SECRET)

    def test_schema_v2_policy_cli_roundtrip_retains_quota_and_replay(self):
        socket_dir = os.environ.get('ARCHX_TEST_POSTGRES_SOCKET')
        dsn = (f'host={socket_dir} dbname=postgres user=postgres' if socket_dir else
               f"host=127.0.0.1 port={int(os.environ.get('ARCHX_TEST_POSTGRES_PORT', '5432'))} "
               'dbname=archx_test user=archx_test password=synthetic-test-only')
        env = dict(os.environ, ARCHX_POSTGRES_DSN=dsn, ARCHX_DEMO_SECRET=SECRET.decode())
        switch_schema(self.engine, 2)
        original = PostgresEngine(connect, SETTINGS, SECRET, schema_version=2)
        replay = PostgresReplay(original)
        pending, used = replay.issue(PEER), replay.issue(PEER)
        self.assertTrue(replay.consume(used, PEER))
        self.assertEqual(original.check(BODY, PEER)['decision'], 'allow')
        with tempfile.TemporaryDirectory() as directory:
            old, new = Path(directory) / 'old', Path(directory) / 'new'
            old.write_text(json.dumps({'max_requests': 5, 'history_seconds': 60}))
            new.write_text(json.dumps({'max_requests': 2, 'history_seconds': 60}))
            def admin(current, target, *extra, secret=SECRET):
                args = [sys.executable, str(ROOT / 'demo/postgres_admin.py'), '--confirm-offline',
                        '--config', str(current), '--target-config', str(target), '--schema-version', '2', *extra]
                result = subprocess.run(args, env=dict(env, ARCHX_DEMO_SECRET=secret.decode()),
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=20)
                self.assertNotIn(secret.decode(), result.stdout + result.stderr)
                self.assertNotIn(dsn, result.stdout + result.stderr)
                self.assertNotIn(directory, result.stdout + result.stderr)
                return result.returncode
            self.assertNotEqual(admin(old, new, secret=b'x'*32), 0)
            # Mismatched current policy and schema-version inputs are refused
            # without mutating quota or metadata.
            with connect() as db:
                intact = (db.execute('SELECT name,value FROM archx_experimental_v1.meta ORDER BY name').fetchall(),
                          db.execute('SELECT count(*) FROM archx_experimental_v1.windows').fetchone())
            wrong = Path(directory) / 'wrong'
            wrong.write_text(json.dumps({'max_requests': 7, 'history_seconds': 60}))
            self.assertNotEqual(admin(wrong, new), 0)
            self.assertNotEqual(admin(old, new, '--schema-version', '1'), 0)
            with connect() as db:
                self.assertEqual(
                    (db.execute('SELECT name,value FROM archx_experimental_v1.meta ORDER BY name').fetchall(),
                     db.execute('SELECT count(*) FROM archx_experimental_v1.windows').fetchone()), intact)
            self.assertEqual(admin(old, new), 0)
            tightened = policy(override={'max_requests': 2, 'history_seconds': 60})
            current = PostgresEngine(connect, tightened, SECRET, schema_version=2)
            self.assertEqual(original.check(BODY, PEER)['decision'], 'storage_error')
            self.assertFalse(PostgresReplay(current).consume(used, PEER))
            self.assertTrue(PostgresReplay(current).consume(pending, PEER))
            self.assertEqual(current.check(BODY, PEER)['decision'], 'allow')
            self.assertEqual(current.check(BODY, PEER)['decision'], 'rate_limited')
            self.assertNotEqual(admin(new, old), 0)
            self.assertEqual(admin(new, old, '--allow-weakening'), 0)
            self.assertEqual(current.check(BODY, PEER)['decision'], 'storage_error')
            restored = PostgresEngine(connect, SETTINGS, SECRET, schema_version=2)
            self.assertFalse(PostgresReplay(restored).consume(pending, PEER))
            self.assertEqual(restored.check(BODY, PEER)['decision'], 'allow')
            self.assertEqual(restored.check(BODY, PEER)['decision'], 'allow')
            self.assertEqual(restored.check(BODY, PEER)['decision'], 'rate_limited')

    def test_maintenance_refuses_extra_table_or_view_without_losing_state(self):
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')
        pending = PostgresReplay(self.engine).issue(PEER)
        target = policy(override={'max_requests': 2, 'history_seconds': 60})
        for kind, definition in (('TABLE', '(value INTEGER)'), ('VIEW', 'AS SELECT 1 AS value')):
            with self.subTest(kind=kind):
                with connect() as db:
                    db.execute(f'CREATE {kind} archx_experimental_v1.synthetic_unexpected_object {definition}')
                    metadata_before = db.execute('SELECT name,value FROM archx_experimental_v1.meta ORDER BY name').fetchall()
                    windows_before = db.execute('SELECT key,start,count FROM archx_experimental_v1.windows ORDER BY key').fetchall()
                with self.assertRaises(sqlite3.DatabaseError): switch_schema(self.engine, 2)
                with self.assertRaises(sqlite3.DatabaseError): switch_policy(self.engine, target)
                with connect() as db:
                    self.assertEqual(db.execute('SELECT name,value FROM archx_experimental_v1.meta ORDER BY name').fetchall(), metadata_before)
                    self.assertEqual(db.execute('SELECT key,start,count FROM archx_experimental_v1.windows ORDER BY key').fetchall(), windows_before)
                    db.execute(f'DROP {kind} archx_experimental_v1.synthetic_unexpected_object')
        self.assertTrue(PostgresReplay(self.engine).consume(pending, PEER))
        switch_schema(self.engine, 2)
        self.assertEqual(PostgresEngine(connect, SETTINGS, SECRET, schema_version=2).check(BODY, PEER)['decision'], 'allow')

    def test_maintenance_refuses_missing_replay_table_without_reset(self):
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')
        with connect() as db:
            before = db.execute('SELECT name,value FROM archx_experimental_v1.meta ORDER BY name').fetchall()
            windows = db.execute('SELECT key,start,count FROM archx_experimental_v1.windows ORDER BY key').fetchall()
            db.execute('DROP TABLE archx_experimental_v1.replay_challenges_v1')
        with self.assertRaises(sqlite3.DatabaseError): switch_schema(self.engine, 2)
        with self.assertRaises(sqlite3.DatabaseError):
            switch_policy(self.engine, policy(override={'max_requests': 2, 'history_seconds': 60}))
        with connect() as db:
            self.assertEqual(db.execute('SELECT name,value FROM archx_experimental_v1.meta ORDER BY name').fetchall(), before)
            self.assertEqual(db.execute('SELECT key,start,count FROM archx_experimental_v1.windows ORDER BY key').fetchall(), windows)

    def test_maintenance_postcheck_failure_rolls_back_changes(self):
        import postgres_engine
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')
        actual = postgres_engine._validate_maintenance_relations
        for transition in (lambda: switch_schema(self.engine, 2),
                           lambda: switch_policy(self.engine, policy(override={'max_requests': 2, 'history_seconds': 60}))):
            with connect() as db:
                before = db.execute('SELECT name,value FROM archx_experimental_v1.meta ORDER BY name').fetchall()
                windows = db.execute('SELECT key,start,count FROM archx_experimental_v1.windows ORDER BY key').fetchall()
            calls = []
            def fail_postcheck(con):
                calls.append(True)
                if len(calls) == 2: raise sqlite3.DatabaseError('synthetic postcheck failure')
                actual(con)
            with patch('postgres_engine._validate_maintenance_relations', side_effect=fail_postcheck):
                with self.assertRaises(sqlite3.DatabaseError): transition()
            self.assertEqual(len(calls), 2)
            with connect() as db:
                self.assertEqual(db.execute('SELECT name,value FROM archx_experimental_v1.meta ORDER BY name').fetchall(), before)
                self.assertEqual(db.execute('SELECT key,start,count FROM archx_experimental_v1.windows ORDER BY key').fetchall(), windows)
            self.assertEqual(PostgresEngine(connect, SETTINGS, SECRET).schema_version, 1)

    def test_schema_mismatch_and_invalid_rows_fail_without_reset(self):
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')
        with connect() as db:
            db.execute('UPDATE archx_experimental_v1.windows SET count=-1')
        with self.assertRaises(sqlite3.DatabaseError): switch_schema(self.engine, 2)
        with connect() as db:
            self.assertEqual(db.execute('SELECT min(count) FROM archx_experimental_v1.windows').fetchone()[0], -1)
            self.assertEqual(db.execute("SELECT value FROM archx_experimental_v1.meta WHERE name='schema'").fetchone()[0], 'postgres-experimental-v1')
        with connect() as db: db.execute('UPDATE archx_experimental_v1.windows SET count=1')
        switch_schema(self.engine, 2)
        current = PostgresEngine(connect, SETTINGS, SECRET, schema_version=2)
        with connect() as db: db.execute('ALTER TABLE archx_experimental_v1.windows DROP CONSTRAINT windows_count_nonnegative')
        self.assertEqual(current.check(BODY, PEER)['decision'], 'storage_error')
        with self.assertRaises(sqlite3.DatabaseError): PostgresEngine(connect, SETTINGS, SECRET, schema_version=2)
        with self.assertRaises(sqlite3.DatabaseError): PostgresEngine(connect, SETTINGS, SECRET)
        with connect() as db:
            self.assertEqual(db.execute('SELECT max(count) FROM archx_experimental_v1.windows').fetchone()[0], 1)

    def test_schema_migration_random_failure_rolls_back_and_new_v2_initializes(self):
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')
        with patch('postgres_engine.secrets.token_hex', return_value='invalid'):
            with self.assertRaises(ValueError): switch_schema(self.engine, 2)
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')
        with self.assertRaises(sqlite3.DatabaseError): PostgresEngine(connect, SETTINGS, SECRET, schema_version=2)
        with connect() as db: db.execute('DROP SCHEMA archx_experimental_v1 CASCADE')
        initialize(connect, SECRET, SETTINGS, schema_version=2)
        new = PostgresEngine(connect, SETTINGS, SECRET, schema_version=2)
        self.assertEqual(new.check(BODY, PEER)['decision'], 'allow')
        with self.assertRaises(ValueError): switch_schema(new, 2)
        with self.assertRaises(ValueError): switch_schema(new, True)

    def test_schema_admin_cli_explicit_transition_and_rollback(self):
        socket_dir = os.environ.get('ARCHX_TEST_POSTGRES_SOCKET')
        dsn = (f'host={socket_dir} dbname=postgres user=postgres' if socket_dir else
               f"host=127.0.0.1 port={int(os.environ.get('ARCHX_TEST_POSTGRES_PORT', '5432'))} "
               'dbname=archx_test user=archx_test password=synthetic-test-only')
        env = dict(os.environ, ARCHX_POSTGRES_DSN=dsn, ARCHX_DEMO_SECRET=SECRET.decode())
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / 'policy.json'
            config.write_text(json.dumps({'max_requests': 5, 'history_seconds': 60}))
            def admin(source, target, offline=True, secret=SECRET, policy_config=config):
                args = [sys.executable, str(ROOT / 'demo/postgres_schema_admin.py'), '--config', str(policy_config),
                        '--source', str(source), '--target', str(target)]
                if offline: args.append('--confirm-offline')
                result = subprocess.run(args, env=dict(env, ARCHX_DEMO_SECRET=secret.decode()),
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=20)
                self.assertNotIn(secret.decode(), result.stdout + result.stderr)
                self.assertNotIn(dsn, result.stdout + result.stderr)
                self.assertNotIn(directory, result.stdout + result.stderr)
                return result.returncode
            self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')
            self.assertNotEqual(admin(1, 2, offline=False), 0)
            # Active quota and replay state plus mismatched secret and current
            # policy inputs: refusals leave meta and windows untouched.
            replay = PostgresReplay(self.engine)
            pending, used = replay.issue(PEER), replay.issue(PEER)
            self.assertTrue(replay.consume(used, PEER))
            with connect() as db:
                intact = (db.execute('SELECT name,value FROM archx_experimental_v1.meta ORDER BY name').fetchall(),
                          db.execute('SELECT count(*) FROM archx_experimental_v1.windows').fetchone())
            wrong = Path(directory) / 'wrong'
            wrong.write_text(json.dumps({'max_requests': 7, 'history_seconds': 60}))
            self.assertNotEqual(admin(1, 2, secret=b'x' * 32), 0)
            self.assertNotEqual(admin(1, 2, policy_config=wrong), 0)
            with connect() as db:
                self.assertEqual(
                    (db.execute('SELECT name,value FROM archx_experimental_v1.meta ORDER BY name').fetchall(),
                     db.execute('SELECT count(*) FROM archx_experimental_v1.windows').fetchone()), intact)
            self.assertEqual(admin(1, 2), 0)
            self.assertNotEqual(admin(1, 2), 0)
            current = PostgresEngine(connect, SETTINGS, SECRET, schema_version=2)
            self.assertEqual(current.check(BODY, PEER)['decision'], 'allow')
            self.assertFalse(PostgresReplay(current).consume(used, PEER))
            self.assertTrue(PostgresReplay(current).consume(pending, PEER))
            self.assertEqual(admin(2, 1), 0)
            restored = PostgresEngine(connect, SETTINGS, SECRET)
            self.assertEqual(restored.check(BODY, PEER)['decision'], 'allow')
            self.assertFalse(PostgresReplay(restored).consume(pending, PEER))

    def test_schema_migration_lost_commit_response_is_ambiguous(self):
        class LostResponse:
            def __init__(self): self.connection = connect()
            def __getattr__(self, name): return getattr(self.connection, name)
            def commit(self):
                self.connection.commit()
                raise ConnectionError('synthetic lost schema commit response')
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')
        self.engine._factory = LostResponse
        with self.assertRaises(sqlite3.DatabaseError): switch_schema(self.engine, 2)
        self.engine._factory = connect
        with self.assertRaises(sqlite3.DatabaseError): PostgresEngine(connect, SETTINGS, SECRET)
        current = PostgresEngine(connect, SETTINGS, SECRET, schema_version=2)
        self.assertEqual(current.check(BODY, PEER)['decision'], 'allow')
        with connect() as db:
            self.assertEqual(db.execute('SELECT max(count) FROM archx_experimental_v1.windows').fetchone()[0], 2)

    @unittest.skipIf(os.environ.get('ARCHX_TEST_POSTGRES_SOCKET'), 'wire proxy requires loopback TCP fixture')
    def test_schema_migration_actual_lost_commit_response(self):
        from postgres_commit_drop_proxy import CommitDropProxy
        import psycopg
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')
        port = int(os.environ.get('ARCHX_TEST_POSTGRES_PORT', '5432'))
        with CommitDropProxy(port) as proxy:
            self.engine._factory = lambda: psycopg.connect(
                host='127.0.0.1', port=proxy.port, user='archx_test',
                password='synthetic-test-only', dbname='archx_test', sslmode='disable', connect_timeout=3)
            with self.assertRaises(sqlite3.DatabaseError): switch_schema(self.engine, 2)
        self.engine._factory = connect
        with self.assertRaises(sqlite3.DatabaseError): PostgresEngine(connect, SETTINGS, SECRET)
        current = PostgresEngine(connect, SETTINGS, SECRET, schema_version=2)
        self.assertEqual(current.check(BODY, PEER)['decision'], 'allow')
        with connect() as db:
            self.assertEqual(db.execute('SELECT max(count) FROM archx_experimental_v1.windows').fetchone()[0], 2)

    def test_policy_migration_restart_rollback_and_stale_workers(self):
        tightened = policy(override={'max_requests': 2, 'history_seconds': 60})
        stale = PostgresEngine(connect, SETTINGS, SECRET)
        replay = PostgresReplay(stale)
        pending, used = replay.issue(PEER), replay.issue(PEER)
        self.assertTrue(replay.consume(used, PEER))
        self.assertEqual(stale.check(BODY, PEER)['decision'], 'allow')
        switch_policy(self.engine, tightened)
        self.assertEqual(stale.check(BODY, PEER)['decision'], 'storage_error')
        with self.assertRaises(ReplayUnavailable): replay.consume(pending, PEER)
        with self.assertRaises(sqlite3.DatabaseError): PostgresEngine(connect, SETTINGS, SECRET)
        current = PostgresEngine(connect, tightened, SECRET)
        current_replay = PostgresReplay(current)
        self.assertFalse(current_replay.consume(used, PEER))
        self.assertTrue(current_replay.consume(pending, PEER))
        self.assertEqual(current.check(BODY, PEER)['decision'], 'allow')
        self.assertEqual(current.check(BODY, PEER)['decision'], 'rate_limited')
        with self.assertRaises(ValueError): switch_policy(current, SETTINGS)
        switch_policy(current, SETTINGS, allow_weakening=True)
        self.assertEqual(current.check(BODY, PEER)['decision'], 'storage_error')
        self.assertEqual(stale.check(BODY, PEER)['decision'], 'storage_error')
        restored = PostgresEngine(connect, SETTINGS, SECRET)
        self.assertFalse(PostgresReplay(restored).consume(pending, PEER))
        self.assertEqual(restored.check(BODY, PEER)['decision'], 'allow')
        self.assertEqual(restored.check(BODY, PEER)['decision'], 'allow')
        self.assertEqual(restored.check(BODY, PEER)['decision'], 'rate_limited')

    def test_policy_admin_cli_upgrade_and_rollback_preserve_state(self):
        socket_dir = os.environ.get('ARCHX_TEST_POSTGRES_SOCKET')
        dsn = (f'host={socket_dir} dbname=postgres user=postgres' if socket_dir else
               f"host=127.0.0.1 port={int(os.environ.get('ARCHX_TEST_POSTGRES_PORT', '5432'))} "
               'dbname=archx_test user=archx_test password=synthetic-test-only')
        env = dict(os.environ, ARCHX_POSTGRES_DSN=dsn, ARCHX_DEMO_SECRET=SECRET.decode())
        with tempfile.TemporaryDirectory() as directory:
            old, new = Path(directory) / 'old', Path(directory) / 'new'
            old.write_text(json.dumps({'max_requests': 5, 'history_seconds': 60}))
            new.write_text(json.dumps({'max_requests': 2, 'history_seconds': 60}))
            def admin(current, target, *extra, offline=True, secret=SECRET):
                args = [sys.executable, str(ROOT / 'demo/postgres_admin.py')]
                if offline: args.append('--confirm-offline')
                args += ['--config', str(current), '--target-config', str(target), *extra]
                result = subprocess.run(args, env=dict(env, ARCHX_DEMO_SECRET=secret.decode()),
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=20)
                self.assertNotIn(secret.decode(), result.stdout + result.stderr)
                self.assertNotIn(dsn, result.stdout + result.stderr)
                self.assertNotIn(directory, result.stdout + result.stderr)
                return result.returncode
            self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')
            self.assertNotEqual(admin(old, new, offline=False), 0)
            # Mismatched secret, current policy and schema-version inputs are
            # refused without mutating quota or metadata.
            with connect() as db:
                intact = (db.execute('SELECT name,value FROM archx_experimental_v1.meta ORDER BY name').fetchall(),
                          db.execute('SELECT count(*) FROM archx_experimental_v1.windows').fetchone())
            wrong = Path(directory) / 'wrong'
            wrong.write_text(json.dumps({'max_requests': 7, 'history_seconds': 60}))
            self.assertNotEqual(admin(wrong, new), 0)
            self.assertNotEqual(admin(old, new, secret=b'x' * 32), 0)
            self.assertNotEqual(admin(old, new, '--schema-version', '2'), 0)
            with connect() as db:
                self.assertEqual(
                    (db.execute('SELECT name,value FROM archx_experimental_v1.meta ORDER BY name').fetchall(),
                     db.execute('SELECT count(*) FROM archx_experimental_v1.windows').fetchone()), intact)
            self.assertEqual(admin(old, new), 0)
            tightened = policy(override={'max_requests': 2, 'history_seconds': 60})
            current = PostgresEngine(connect, tightened, SECRET)
            self.assertEqual(current.check(BODY, PEER)['decision'], 'allow')
            self.assertNotEqual(admin(new, old), 0)
            self.assertEqual(admin(new, old, '--allow-weakening'), 0)
            self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'storage_error')
            restored = PostgresEngine(connect, SETTINGS, SECRET)
            self.assertEqual(restored.check(BODY, PEER)['decision'], 'allow')
            self.assertEqual(restored.check(BODY, PEER)['decision'], 'allow')
            self.assertEqual(restored.check(BODY, PEER)['decision'], 'allow')
            self.assertEqual(restored.check(BODY, PEER)['decision'], 'rate_limited')

    def test_policy_migration_lost_commit_is_ambiguous_without_reset(self):
        class LostResponse:
            def __init__(self): self.connection = connect()
            def __getattr__(self, name): return getattr(self.connection, name)
            def commit(self):
                self.connection.commit()
                raise ConnectionError('synthetic lost policy commit response')
        replay = PostgresReplay(self.engine)
        pending = replay.issue(PEER)
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')
        target = policy(override={'max_requests': 2, 'history_seconds': 60})
        self.engine._factory = LostResponse
        try:
            with self.assertRaises(sqlite3.DatabaseError): switch_policy(self.engine, target)
        finally:
            self.engine._factory = connect
        with self.assertRaises(sqlite3.DatabaseError): PostgresEngine(connect, SETTINGS, SECRET)
        current = PostgresEngine(connect, target, SECRET)
        self.assertTrue(PostgresReplay(current).consume(pending, PEER))
        self.assertEqual(current.check(BODY, PEER)['decision'], 'allow')
        self.assertEqual(current.check(BODY, PEER)['decision'], 'rate_limited')

    def test_policy_migration_entropy_failure_rolls_back(self):
        tightened = policy(override={'max_requests': 2, 'history_seconds': 60})
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')
        with patch('postgres_engine.secrets.token_hex', return_value='invalid'):
            with self.assertRaises(ValueError): switch_policy(self.engine, tightened)
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')
        self.assertEqual(PostgresEngine(connect, SETTINGS, SECRET).check(BODY, PEER)['decision'], 'allow')
        with self.assertRaises(sqlite3.DatabaseError): PostgresEngine(connect, tightened, SECRET)

    def test_runtime_replay_configuration_mutation_fails_closed(self):
        store = PostgresReplay(self.engine)
        token = store.issue(PEER)
        for name, value in (('ttl', 1), ('capacity', 1), ('per_peer', 1), ('clock', lambda: 1)):
            with self.subTest(name=name), patch.object(store, name, value):
                with self.assertRaises(ReplayUnavailable): store.consume(token, PEER)
        with patch.object(self.engine, 'clock', lambda: 1):
            self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'storage_error')
            with self.assertRaises(ReplayUnavailable): store.consume(token, PEER)
        self.assertTrue(store.consume(token, PEER))
        self.assertFalse(store.consume(token, PEER))

    def test_replay_across_instances_and_single_consumption(self):
        stores = [PostgresReplay(PostgresEngine(connect, SETTINGS, SECRET)) for _ in range(10)]
        nonce = stores[0].issue(PEER)
        self.assertFalse(stores[0].consume(nonce, '192.0.2.18'))
        with ThreadPoolExecutor(max_workers=10) as pool:
            results = list(pool.map(lambda store: store.consume(nonce, PEER), stores))
        self.assertEqual(results.count(True), 1)
        self.assertEqual(results.count(False), 9)

    def test_service_precharge_and_real_policy(self):
        services = [RequestService(PostgresEngine(connect, SETTINGS, SECRET)) for _ in range(2)]
        values = [services[i % 2].check(BODY, PEER)['decision'] for i in range(6)]
        self.assertEqual(values, ['allow'] * 5 + ['rate_limited'])
        with connect() as db:
            counts = sorted(x[0] for x in db.execute('SELECT count FROM archx_experimental_v1.windows'))
        self.assertEqual(counts, [5, 6])

    def test_two_http_processes_sealed_replay_and_restart(self):
        from nacl.public import PrivateKey
        from sealed_payload import seal
        ctx = multiprocessing.get_context('spawn')
        queue = ctx.Queue()
        processes = []
        def start():
            process = ctx.Process(target=http_node, args=(queue,))
            process.start(); processes.append(process)
            return queue.get(timeout=20)
        try:
            first, second = start(), start()
            status, challenge = http_request(first, '/api/v2/challenge')
            self.assertEqual(status, 200)
            body = dict(BODY, nonce=challenge['nonce'])
            box = seal(body, bytes(PrivateKey(bytes(range(32))).public_key))
            self.assertEqual(http_request(second, '/api/v2/check', box)[1]['decision'], 'allow')
            self.assertEqual(http_request(first, '/api/v2/check', box)[1]['reason'], 'replay_rejected')
            processes[1].terminate(); processes[1].join(10)
            restarted = start()
            self.assertEqual(http_request(restarted, '/api/v2/check', box)[1]['reason'], 'replay_rejected')
        finally:
            for process in processes:
                if process.is_alive(): process.terminate()
                process.join(10)
            queue.close(); queue.join_thread()

    def test_lock_timeout_fails_closed_then_recovers(self):
        holder = connect()
        try:
            holder.execute('SELECT last_time FROM archx_experimental_v1.guard WHERE id=1 FOR UPDATE')
            self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'storage_error')
            with self.assertRaises(ReplayUnavailable): PostgresReplay(self.engine).issue(PEER)
        finally:
            holder.rollback(); holder.close()
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')

    def test_idle_writer_is_terminated_rollback_and_other_writer_recovers(self):
        stalled = self.engine.connect()
        try:
            self.assertEqual(stalled.execute('SHOW idle_in_transaction_session_timeout').fetchone()[0], '2s')
            self.engine._begin_writer(stalled)
            stalled.execute("INSERT INTO windows(key,start,count) VALUES ('synthetic-idle', 1, 1)")
            # Simulate a client that stops sending requests while holding the guard.
            # The server must release the lock and roll back its uncommitted write.
            time.sleep(3)
            self.assertEqual(PostgresEngine(connect, SETTINGS, SECRET).check(BODY, PEER)['decision'], 'allow')
            with self.assertRaises(sqlite3.DatabaseError):
                stalled.execute('SELECT 1')
            with connect() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM archx_experimental_v1.windows WHERE key='synthetic-idle'").fetchone()[0], 0)
        finally:
            stalled.rollback()
            stalled.close()

    def test_stalled_request_fails_closed_while_peer_recovers(self):
        peer = PostgresEngine(connect, SETTINGS, SECRET)
        # The pipelined check no longer runs through _begin_writer; the stall
        # hook moves to _validate_begin, which runs in the same place the
        # old hook did: after the guard is locked, inside the open transaction.
        original = self.engine._validate_begin
        holding = threading.Event()

        def stall_after_guard(guard, row, **kwargs):
            result = original(guard, row, **kwargs)
            holding.set()
            time.sleep(3)
            return result

        with patch.object(self.engine, '_validate_begin', side_effect=stall_after_guard):
            with ThreadPoolExecutor(max_workers=1) as pool:
                first = pool.submit(self.engine.check, BODY, PEER)
                self.assertTrue(holding.wait(5))
                # Start while the first transaction still owns the guard.
                time.sleep(.5)
                self.assertEqual(peer.check(BODY, PEER)['decision'], 'allow')
                self.assertEqual(first.result(timeout=10)['decision'], 'storage_error')
        with connect() as db:
            counts = [row[0] for row in db.execute('SELECT count FROM archx_experimental_v1.windows')]
        self.assertTrue(counts)
        self.assertTrue(all(count == 1 for count in counts))

    def _seed_expired_windows(self, count):
        with connect() as db:
            for i in range(count):
                db.execute('INSERT INTO archx_experimental_v1.windows(key,start,count) VALUES (%s,%s,1)',
                           ('expired-seed-' + str(i), time.time() - 120))
            db.commit()

    def test_small_expired_backlog_is_pruned_without_capacity(self):
        # Fewer expired rows than the prune budget: the check removes them
        # all and proceeds instead of reporting a busy system.
        self._seed_expired_windows(5)
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')
        with connect() as db:
            self.assertEqual(db.execute(
                'SELECT count(*) FROM archx_experimental_v1.windows '
                'WHERE start <= EXTRACT(EPOCH FROM clock_timestamp())::double precision - 60'
            ).fetchone()[0], 0)

    def test_prune_budget_boundary_reports_capacity_only_over_budget(self):
        # Exactly the budget: everything is removed, the check proceeds.
        self._seed_expired_windows(64)
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')
        with connect() as db:
            db.execute('DELETE FROM archx_experimental_v1.windows')
            db.commit()
        # One row over the budget: the prune hits its limit and rows remain.
        self._seed_expired_windows(65)
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'capacity_exceeded')

    def test_row_expiring_after_prune_does_not_report_capacity(self):
        # Regression: a row that becomes expired between the prune DELETE and
        # its probe (the delete is neutralised here to reproduce that gap)
        # must not be mistaken for an exceeded prune budget.
        import postgres_engine
        self._seed_expired_windows(5)
        original = postgres_engine._Connection.execute

        def gap_execute(self, sql, params=()):
            if sql.startswith('DELETE FROM windows WHERE key IN'):
                return original(self, "DELETE FROM windows WHERE key = '__gap_sentinel__'")
            return original(self, sql, params)

        with patch.object(postgres_engine._Connection, 'execute', gap_execute):
            self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')

    def test_dead_pooled_session_is_retried_once(self):
        # A restart leaves a pooled connection that still validates as idle
        # but dies at first use. The check retries once on a fresh
        # connection instead of failing closed against a healthy primary.
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')
        # Take the pooled backend out of the pool, terminate it from another
        # session (like a primary restart), then hand it back.
        raw = self.engine._pool.get_nowait()
        pid = raw.execute('SELECT pg_backend_pid()').fetchone()[0]
        raw.commit()
        with connect() as db:
            db.execute('SELECT pg_terminate_backend(%s)', (pid,))
        self.engine._pool.put_nowait(raw)
        checked = []
        original = self.engine._checked

        def counted(*args, **kwargs):
            checked.append(1)
            return original(*args, **kwargs)

        self.engine._checked = counted
        try:
            decision = self.engine.check(BODY, PEER)['decision']
        finally:
            self.engine._checked = original
        self.assertEqual(len(checked), 2)
        self.assertEqual(decision, 'allow')

    def test_synthetic_wait_sampler_observes_held_guard_lock(self):
        from postgres_wait_sampler import WaitSampler, validate
        holder = connect()
        sampler = WaitSampler(connect, interval=.05)
        try:
            holder.execute('SELECT last_time FROM archx_experimental_v1.guard WHERE id=1 FOR UPDATE')
            sampler.start()
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(self.engine.check, BODY, PEER)
                deadline = time.monotonic() + 1.5
                while time.monotonic() < deadline and sampler.snapshot()['peaks']['active_lock'] == 0:
                    time.sleep(.025)
                observed = sampler.snapshot()
                self.assertGreater(observed['peaks']['active_lock'], 0)
                holder.rollback()
                self.assertEqual(future.result(timeout=10)['decision'], 'allow')
        finally:
            holder.rollback(); holder.close(); sampler.stop()
        observed = validate(sampler.snapshot())
        self.assertTrue(observed['collector_stopped'])
        self.assertGreater(observed['samples'], 0)
        self.assertEqual(observed['failures'], 0)

    def test_state_clock_is_sampled_after_waiting_for_guard(self):
        holder = connect()
        try:
            holder.execute('SELECT last_time FROM archx_experimental_v1.guard WHERE id=1 FOR UPDATE')
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(self.engine.check, BODY, PEER)
                time.sleep(.25)
                self.assertFalse(future.done(), 'writer did not wait on the guard')
                before_release = holder.execute('SELECT EXTRACT(EPOCH FROM clock_timestamp())::double precision').fetchone()[0]
                holder.commit()
                self.assertEqual(future.result(timeout=10)['decision'], 'allow')
            with connect() as db:
                last = db.execute('SELECT last_time FROM archx_experimental_v1.guard WHERE id=1').fetchone()[0]
            self.assertGreaterEqual(last, before_release)
        finally:
            holder.rollback(); holder.close()

    def test_cluster_identity_mismatch_fails_closed_without_repair(self):
        for marker, value in (('cluster_system', '0'), ('cluster_timeline', '00000000')):
            with self.subTest(marker=marker):
                with connect() as db:
                    original = db.execute('SELECT value FROM archx_experimental_v1.meta WHERE name=%s', (marker,)).fetchone()[0]
                    db.execute('UPDATE archx_experimental_v1.meta SET value=%s WHERE name=%s', (value, marker))
                self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'storage_error')
                with self.assertRaises(sqlite3.DatabaseError): PostgresEngine(connect, SETTINGS, SECRET)
                with connect() as db:
                    self.assertEqual(db.execute('SELECT value FROM archx_experimental_v1.meta WHERE name=%s', (marker,)).fetchone()[0], value)
                    db.execute('UPDATE archx_experimental_v1.meta SET value=%s WHERE name=%s', (original, marker))
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')

    def test_database_clock_backward_and_missing_guard_fail_closed(self):
        with connect() as db:
            db.execute('UPDATE archx_experimental_v1.guard SET last_time=extract(epoch from clock_timestamp())+1000')
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'storage_error')
        with connect() as db:
            db.execute('DELETE FROM archx_experimental_v1.guard')
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'storage_error')
        with connect() as db:
            db.execute('INSERT INTO archx_experimental_v1.guard(id,last_time) VALUES(1,NULL)')
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')

    def test_demo_server_explicit_postgres_selection(self):
        import server
        import psycopg
        class FakeServer:
            last = None
            def __init__(self, *args, **kwargs): FakeServer.last = self
            def serve_forever(self, **kwargs): pass
            def server_close(self): pass
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / 'policy.json'
            config.write_text(json.dumps({'max_requests': 5, 'history_seconds': 60}))
            args = ['server.py', '--experimental-postgres', '--config', str(config),
                    '--sealed-private-key', 'synthetic-key']
            socket = os.environ.get('ARCHX_TEST_POSTGRES_SOCKET')
            dsn = (f'host={socket} dbname=postgres user=postgres' if socket else
                   f"host=127.0.0.1 port={int(os.environ.get('ARCHX_TEST_POSTGRES_PORT', '5432'))} "
                   'dbname=archx_test user=archx_test password=synthetic-test-only')
            env = {'ARCHX_DEMO_SECRET': SECRET.decode(), 'ARCHX_POSTGRES_DSN': dsn}
            with patch.object(sys, 'argv', args), patch.dict(os.environ, env), \
                    patch.object(server, 'BoundedDemoServer', FakeServer), \
                    patch.object(server, 'read_key', return_value=bytes(range(32))), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                server.main()
            self.assertEqual(FakeServer.last.storage_mode, 'postgres-experimental')
            self.assertIsInstance(FakeServer.last.replay, PostgresReplay)
            self.assertEqual(FakeServer.last.engine.check(BODY, PEER)['decision'], 'allow')
            switch_schema(self.engine, 2)
            with patch.object(sys, 'argv', args + ['--experimental-postgres-schema', '2']), patch.dict(os.environ, env), \
                    patch.object(server, 'BoundedDemoServer', FakeServer), \
                    patch.object(server, 'read_key', return_value=bytes(range(32))), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                server.main()
            self.assertEqual(FakeServer.last.engine.schema_version, 2)
            self.assertEqual(FakeServer.last.engine.check(BODY, PEER)['decision'], 'allow')

    def test_two_actual_demo_server_processes(self):
        from nacl.public import PrivateKey
        from sealed_payload import seal
        socket_dir = os.environ.get('ARCHX_TEST_POSTGRES_SOCKET')
        dsn = (f'host={socket_dir} dbname=postgres user=postgres' if socket_dir else
               f"host=127.0.0.1 port={int(os.environ.get('ARCHX_TEST_POSTGRES_PORT', '5432'))} "
               'dbname=archx_test user=archx_test password=synthetic-test-only')
        env = dict(os.environ, ARCHX_POSTGRES_DSN=dsn, ARCHX_DEMO_SECRET=SECRET.decode())
        processes = []
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / 'policy.json'
            config.write_text(json.dumps({'max_requests': 5, 'history_seconds': 60}))
            key = root / 'key'
            key.write_text(bytes(range(32)).hex()); key.chmod(0o600)
            def start():
                with socket.socket() as reservation:
                    reservation.bind(('127.0.0.1', 0))
                    port = reservation.getsockname()[1]
                proc = subprocess.Popen([sys.executable, str(ROOT / 'demo/server.py'),
                                         '--host', '127.0.0.1', '--port', str(port),
                                         '--experimental-postgres', '--config', str(config),
                                         '--sealed-private-key', str(key)], env=env,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                processes.append(proc)
                deadline = time.monotonic() + 20
                while time.monotonic() < deadline:
                    if proc.poll() is not None: self.fail('synthetic demo server exited during startup')
                    try:
                        if http_request(port, '/api/v2/config')[0] == 200: return port
                    except (OSError, http.client.HTTPException): pass
                    time.sleep(.05)
                self.fail('synthetic demo server did not become ready')
            try:
                first, second = start(), start()
                status, challenge = http_request(first, '/api/v2/challenge')
                self.assertEqual(status, 200)
                body = dict(BODY, nonce=challenge['nonce'])
                box = seal(body, bytes(PrivateKey(bytes(range(32))).public_key))
                self.assertEqual(http_request(second, '/api/v2/check', box)[1]['decision'], 'allow')
                processes[1].terminate(); processes[1].wait(10)
                restarted = start()
                self.assertEqual(http_request(restarted, '/api/v2/check', box)[1]['reason'], 'replay_rejected')
            finally:
                for proc in processes:
                    if proc.poll() is None: proc.terminate()
                    try: proc.wait(10)
                    except subprocess.TimeoutExpired: proc.kill(); proc.wait(10)

    def test_negative_stale_database_can_resurrect_replay_and_lose_quota(self):
        # Deliberately model an unfenced stale restore; a transaction lock alone
        # cannot establish freshness or prevent resurrection after failover.
        replay = PostgresReplay(self.engine)
        nonce = replay.issue(PEER)
        with connect() as db:
            saved = db.execute('SELECT token,peer,expires FROM archx_experimental_v1.replay_challenges_v1').fetchall()
        self.assertTrue(replay.consume(nonce, PEER))
        for _ in range(5): self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')
        with connect() as db:
            db.execute('DELETE FROM archx_experimental_v1.windows')
            with db.cursor() as cur:
                cur.executemany('INSERT INTO archx_experimental_v1.replay_challenges_v1 VALUES(%s,%s,%s)', saved)
        self.assertTrue(replay.consume(nonce, PEER))
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')

    def test_lost_commit_response_fails_closed_but_can_charge(self):
        class LostResponse:
            def __init__(self): self.connection = connect()
            def __getattr__(self, name): return getattr(self.connection, name)
            def commit(self):
                self.connection.commit()
                raise ConnectionError('synthetic lost commit response')
        self.engine._factory = LostResponse
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'storage_error')
        self.engine._factory = connect
        with connect() as db:
            counts = sorted(row[0] for row in db.execute('SELECT count FROM archx_experimental_v1.windows'))
        self.assertEqual(counts, [1, 1])
        # This backend has no idempotency receipt; a retry charges a second time.
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')
        with connect() as db:
            counts = sorted(row[0] for row in db.execute('SELECT count FROM archx_experimental_v1.windows'))
        self.assertEqual(counts, [2, 2])

    @unittest.skipIf(os.environ.get('ARCHX_TEST_POSTGRES_SOCKET'), 'wire proxy requires loopback TCP fixture')
    def test_actual_lost_commit_response_fails_closed(self):
        from postgres_commit_drop_proxy import CommitDropProxy
        import psycopg
        port = int(os.environ.get('ARCHX_TEST_POSTGRES_PORT', '5432'))
        with CommitDropProxy(port) as proxy:
            self.engine._factory = lambda: psycopg.connect(
                host='127.0.0.1', port=proxy.port, user='archx_test',
                password='synthetic-test-only', dbname='archx_test', sslmode='disable', connect_timeout=3)
            self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'storage_error')
        self.engine._factory = connect
        with connect() as db:
            counts = sorted(row[0] for row in db.execute('SELECT count FROM archx_experimental_v1.windows'))
        self.assertEqual(counts, [1, 1])

    def test_autocommit_and_preexisting_transaction_are_rejected(self):
        def autocommit():
            connection = connect()
            connection.autocommit = True
            return connection
        def active_transaction():
            connection = connect()
            connection.execute('SELECT 1')
            return connection
        for factory in (autocommit, active_transaction):
            with self.subTest(factory=factory), self.assertRaises(sqlite3.DatabaseError):
                PostgresEngine(factory, SETTINGS, SECRET)
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')

    def test_default_persistence_and_errors_do_not_expose_raw_inputs(self):
        replay = PostgresReplay(self.engine)
        nonce = replay.issue(PEER)
        result = self.engine.check(BODY, PEER)
        self.assertEqual(result['decision'], 'allow')
        with connect() as db:
            values = []
            for table in ('meta', 'windows', 'observations', 'signals', 'replay_challenges_v1'):
                values.extend(db.execute('SELECT * FROM archx_experimental_v1.' + table).fetchall())
        persisted = repr(values)
        for private in (SECRET.decode(), PEER, nonce, BODY['signals']['machine_id']):
            self.assertNotIn(private, persisted)
            self.assertNotIn(private, repr(result))
        def unavailable(): raise RuntimeError('synthetic-private-marker')
        self.engine._factory = unavailable
        outcome = RequestService(self.engine).check(BODY, PEER)
        self.assertEqual(outcome['decision'], 'storage_error')
        self.assertNotIn('synthetic-private-marker', repr(outcome))

    def test_disconnected_factory_returns_storage_error(self):
        def down(): raise RuntimeError('private-marker')
        self.engine._factory = down
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'storage_error')
        with self.assertRaises(ReplayUnavailable) as err: PostgresReplay(self.engine).issue(PEER)
        self.assertNotIn('private-marker', str(err.exception))


if __name__ == '__main__': unittest.main(verbosity=2)
