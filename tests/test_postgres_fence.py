"""Synthetic tests for the independent fencing authority.

The FenceStore tests are pure-python and always run. Engine tests require an
explicitly enabled disposable PostgreSQL fixture: they delete and modify
fixture state, so never point them at a real database.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'demo'), str(ROOT / 'tools')]
from engine import policy
from fence import FenceStore
from postgres_engine import PostgresEngine, PostgresReplay, initialize, rebind_fence
from signal_validation import synthetic_signal

SECRET = b'synthetic-postgres-backup-key-at-least-32-bytes'
SETTINGS = policy(override={'max_requests': 5, 'history_seconds': 60})
BODY = {'signals': {'machine_id': synthetic_signal('machine_id', 'postgres-fence')}}
PEER = '192.0.2.44'
_ZERO = '0' * 64

_CHILD = r'''
import json, os, sys
sys.path[:0] = [os.environ['ARCHX_TEST_ROOT'] + '/demo']
from engine import policy
from fence import FenceStore
from postgres_engine import PostgresEngine
from signal_validation import synthetic_signal
secret = b'synthetic-postgres-backup-key-at-least-32-bytes'
settings = policy(override={'max_requests': 5, 'history_seconds': 60})
body = {'signals': {'machine_id': synthetic_signal('machine_id', 'postgres-fence')}}
def connect():
    import psycopg
    socket = os.environ.get('ARCHX_TEST_POSTGRES_SOCKET')
    if socket:
        if not os.path.isabs(socket): raise RuntimeError('absolute socket required')
        return psycopg.connect(host=socket, dbname='postgres', user='postgres', connect_timeout=3)
    port = int(os.environ.get('ARCHX_TEST_POSTGRES_PORT', '5432'))
    return psycopg.connect(host='127.0.0.1', port=port, user='archx_test',
                           password='synthetic-test-only', dbname='archx_test', connect_timeout=3)
fence = FenceStore(os.environ['ARCHX_TEST_FENCE'], secret)
engine = PostgresEngine(connect, settings, secret, fence=fence)
count = int(sys.argv[1])
decisions = [engine.check(body, '192.0.2.44')['decision'] for _ in range(count)]
print(json.dumps({'decisions': decisions, 'epoch': fence.status()['epoch']}))
'''

_APPEND_CHILD = r'''
import os, sys
sys.path[:0] = [sys.argv[1] + '/demo']
from fence import FenceStore
store = FenceStore(sys.argv[2], b'synthetic-fence-store-key-at-least-32-bytes')
for i in range(20):
    store.append('child-' + sys.argv[3])
print(store.status()['epoch'])
'''


class FenceStoreTests(unittest.TestCase):
    """Pure-python fence chain semantics; no database involved."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = str(Path(self.temp.name) / 'fence')
        self.store = FenceStore(self.path, b'synthetic-fence-store-key-at-least-32-bytes')

    def test_genesis_append_and_verify_chain(self):
        self.assertEqual(self.store.tip(), _ZERO)
        self.assertEqual(self.store.status(), {'epoch': -1, 'tip': _ZERO})
        first = self.store.append('operation')
        self.assertNotEqual(first, _ZERO)
        self.assertEqual(self.store.tip(), first)
        second = self.store.advance('operator')
        self.assertEqual(self.store.status()['epoch'], 1)
        self.assertEqual(self.store.verify(), second)
        self.assertNotEqual(first, second)

    def test_missing_empty_and_tampered_tails_fail(self):
        # A missing file is the genesis tip: harmless only while unbound.
        self.assertEqual(self.store.tip(), _ZERO)
        self.assertEqual(self.store.verify(), _ZERO)
        self.store.append('operation')
        good = self.path + '.good'
        data = Path(self.path).read_bytes()
        Path(good).write_bytes(data)
        # Corrupt the authenticated tail: the final JSON byte becomes invalid,
        # so neither tip reads nor the chain walk accept it.
        Path(self.path).write_bytes(data[:-2] + b'y\n')
        with self.assertRaises(ValueError):
            self.store.tip()
        with self.assertRaises(ValueError):
            self.store.verify()
        # A wrong secret cannot authenticate the intact chain either.
        Path(self.path).write_bytes(data)
        other = FenceStore(self.path, b'other-synthetic-fence-key-at-least-32-bytes')
        with self.assertRaises(ValueError):
            other.tip()
        with self.assertRaises(ValueError):
            other.verify()
        # Truncation to empty falls back to genesis; a bound database would
        # refuse the disagreement with its stored tip instead.
        Path(self.path).write_bytes(b'')
        self.assertEqual(self.store.tip(), _ZERO)

    def test_invalid_records_and_paths_refused(self):
        with self.assertRaises(ValueError):
            FenceStore('relative/fence', SECRET)
        with self.assertRaises(ValueError):
            FenceStore(self.path, b'short')
        with self.assertRaises(ValueError):
            self.store.append('')
        # A garbage tail line is refused rather than treated as genesis.
        with open(self.path, 'wb') as out:
            out.write(b'not-json\n')
        with self.assertRaises(ValueError):
            self.store.tip()

    def test_concurrent_appends_serialize_into_one_chain(self):
        count = 3
        running = [subprocess.Popen(
            [sys.executable, '-c', _APPEND_CHILD, str(ROOT), self.path, str(index)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for index in range(count)]
        for proc in running:
            out, err = proc.communicate(timeout=60)
            self.assertEqual(proc.returncode, 0, err)
        # Every child appended 20 records; the chain must contain each epoch
        # exactly once with no gaps or forks.
        tip = self.store.verify()
        self.assertEqual(self.store.status()['epoch'], count * 20 - 1)
        self.assertEqual(tip, self.store.tip())


def connect():
    if os.environ.get('ARCHX_ENABLE_POSTGRES_ENGINE') != '1':
        raise RuntimeError('isolated fixture opt-in required')
    import psycopg
    socket = os.environ.get('ARCHX_TEST_POSTGRES_SOCKET')
    if socket:
        if not os.path.isabs(socket): raise ValueError('absolute fixture socket required')
        return psycopg.connect(host=socket, dbname='postgres', user='postgres', connect_timeout=3)
    port = int(os.environ.get('ARCHX_TEST_POSTGRES_PORT', '5432'))
    if not 1024 <= port <= 65535: raise ValueError('invalid fixture port')
    return psycopg.connect(host='127.0.0.1', port=port, user='archx_test',
                           password='synthetic-test-only', dbname='archx_test', connect_timeout=3)


@unittest.skipUnless(os.environ.get('ARCHX_ENABLE_POSTGRES_ENGINE') == '1',
                     'isolated PostgreSQL fixture not enabled')
class PostgresFenceTests(unittest.TestCase):
    def setUp(self):
        with connect() as db:
            db.execute('DROP SCHEMA IF EXISTS archx_experimental_v1 CASCADE')
        initialize(connect, SECRET, SETTINGS)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.fence_path = str(self.root / 'fence')
        self.fence = FenceStore(self.fence_path, SECRET)
        self.engine = PostgresEngine(connect, SETTINGS, SECRET, fence=self.fence)

    def tearDown(self):
        with connect() as db:
            db.execute('DROP SCHEMA IF EXISTS archx_experimental_v1 CASCADE')

    def bind(self):
        rebind_fence(self.engine)

    def meta(self):
        with connect() as db:
            return dict(db.execute('SELECT name,value FROM archx_experimental_v1.meta').fetchall())

    def test_unbound_store_refuses_operations_until_explicit_bind(self):
        # Construction only probes; it never binds or advances the fence.
        self.assertEqual(self.fence.status()['epoch'], -1)
        self.assertIsNone(self.meta().get('fence_tip'))
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'storage_error')
        self.assertEqual(self.fence.status()['epoch'], -1)
        self.bind()
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')
        self.assertEqual(self.meta()['fence_tip'], self.fence.tip())

    def test_every_operation_advances_fence_and_keeps_both_witnesses_synced(self):
        self.bind()
        for _ in range(3):
            self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')
            self.assertEqual(self.meta()['fence_tip'], self.fence.tip())
        self.assertEqual(self.fence.status()['epoch'], 3)
        # A fresh engine instance over the same store and fence agrees.
        other = PostgresEngine(connect, SETTINGS, SECRET, fence=self.fence)
        self.assertEqual(other.check(BODY, PEER)['decision'], 'allow')
        self.assertEqual(self.meta()['fence_tip'], self.fence.tip())

    def test_cross_process_quota_and_replay_share_one_fenced_authority(self):
        self.bind()
        env = dict(os.environ, ARCHX_TEST_ROOT=str(ROOT), ARCHX_TEST_FENCE=self.fence_path)
        def run(count):
            result = subprocess.run([sys.executable, '-c', _CHILD, str(count)],
                                    env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)
        charged = run(5)
        self.assertEqual(charged['decisions'], ['allow'] * 5)
        observed = run(1)
        # Quota is shared through the database; the second process observes
        # the first process's charges as rate limiting, not a fresh bucket.
        self.assertEqual(observed['decisions'], ['rate_limited'])
        self.assertEqual(self.fence.verify(), self.fence.tip())
        self.assertEqual(self.meta()['fence_tip'], self.fence.tip())
        # bind(1) + five charges + one refused check = seven records, so the
        # zero-based epoch counter ends at six.
        self.assertEqual(self.fence.status()['epoch'], 6)
        # Replay state crosses the same authority.
        replay = PostgresReplay(self.engine)
        pending, used = replay.issue(PEER), replay.issue(PEER)
        self.assertTrue(replay.consume(used, PEER))
        self.assertFalse(replay.consume(used, PEER))
        self.assertEqual(self.meta()['fence_tip'], self.fence.tip())

    def test_stale_restored_metadata_is_refused_then_explicitly_rebindable(self):
        self.bind()
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')
        stale_tip = self.meta()['fence_tip']
        for _ in range(2):
            self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')
        # A raw schema restore (for example a pg_dump taken earlier) puts the
        # old fence tip back while the independent chain has moved on.
        with connect() as db:
            db.execute("UPDATE archx_experimental_v1.meta SET value=%s WHERE name='fence_tip'",
                       (stale_tip,))
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'storage_error')
        # Accepting the current state is an explicit operator action.
        rebind_fence(self.engine)
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')
        self.assertEqual(self.meta()['fence_tip'], self.fence.tip())

    def test_cloned_or_foreign_fence_store_is_refused(self):
        self.bind()
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')
        # A cloned primary reaches the database but has no copy of the
        # independent fence file: its store is genesis while meta is not.
        clone = FenceStore(str(self.root / 'clone-fence'), SECRET)
        cloned = PostgresEngine(connect, SETTINGS, SECRET, fence=clone)
        self.assertEqual(cloned.check(BODY, PEER)['decision'], 'storage_error')
        # Promotion through a changed cluster timeline is refused separately
        # by the existing identity checks (tests/test_postgres_failover.py).

    def test_tampered_truncated_or_missing_fence_file_fails_closed(self):
        self.bind()
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')
        data = Path(self.fence_path).read_bytes()
        Path(self.fence_path).write_bytes(data[:-2] + b'x\n')
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'storage_error')
        Path(self.fence_path).write_bytes(data)
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')
        Path(self.fence_path).write_bytes(b'')
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'storage_error')
        os.unlink(self.fence_path)
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'storage_error')
        # The operator accepts the surviving database state explicitly.
        rebind_fence(self.engine)
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')

    def test_crash_between_fence_append_and_commit_fails_closed_then_resyncs(self):
        self.bind()
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')
        # Simulate a crash after the external append but before the database
        # commit: the fence runs ahead and every operation refuses.
        self.fence.append('operation')
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'storage_error')
        rebind_fence(self.engine)
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')
        self.assertEqual(self.meta()['fence_tip'], self.fence.tip())

    def test_rolled_back_operation_does_not_advance_the_fence(self):
        self.bind()
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')
        before = self.fence.status()['epoch']

        class Faulty:
            def __init__(self, raw):
                self._raw = raw
            def execute(self, sql, params=()):
                if 'INSERT INTO observations' in sql:
                    raise RuntimeError('injected statement failure')
                return self._raw.execute(sql, params)
            def __getattr__(self, name):
                return getattr(self._raw, name)

        def faulty_connect():
            return Faulty(connect())
        faulty = PostgresEngine(faulty_connect, SETTINGS, SECRET, fence=self.fence)
        # A fresh signal forces the new-observation INSERT that faults.
        fault_body = {'signals': {'machine_id': synthetic_signal('machine_id', 'postgres-fence-fault')}}
        self.assertEqual(faulty.check(fault_body, '192.0.2.45')['decision'], 'storage_error')
        # The transaction rolled back before commit, so the fence did not
        # move and the healthy engine continues without operator action.
        self.assertEqual(self.fence.status()['epoch'], before)
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')

    def test_bound_store_refuses_an_engine_without_a_fence(self):
        self.bind()
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')
        plain = PostgresEngine(connect, SETTINGS, SECRET)
        self.assertEqual(plain.check(BODY, PEER)['decision'], 'storage_error')
        # The fenced engine keeps working; detaching is never silent.
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')

    def test_backup_restore_returns_unbound_until_explicit_rebind(self):
        from postgres_backup import create_backup, restore_backup
        self.bind()
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')
        backup, manifest = self.root / 'backup', self.root / 'manifest'
        create_backup(self.engine, backup, manifest)
        self.assertNotIn('fence_tip', json.loads(backup.read_bytes())['meta'])
        restore_backup(connect, SECRET, SETTINGS, backup, manifest)
        # Restores never inherit fence state; a fresh instance (fresh
        # generation cache) is refused by the fence alone until rebind.
        fresh = PostgresEngine(connect, SETTINGS, SECRET, fence=self.fence)
        self.assertEqual(fresh.check(BODY, PEER)['decision'], 'storage_error')
        rebind_fence(fresh)
        self.assertEqual(fresh.check(BODY, PEER)['decision'], 'allow')
        self.assertEqual(self.meta()['fence_tip'], self.fence.tip())

    def test_cli_show_verify_bind_advance_resync_roundtrip(self):
        dsn = (f"host={os.environ.get('ARCHX_TEST_POSTGRES_SOCKET')} dbname=postgres user=postgres"
               if os.environ.get('ARCHX_TEST_POSTGRES_SOCKET') else
               f"host=127.0.0.1 port={int(os.environ.get('ARCHX_TEST_POSTGRES_PORT', '5432'))} "
               'dbname=archx_test user=archx_test password=synthetic-test-only')
        env = dict(os.environ, ARCHX_POSTGRES_DSN=dsn, ARCHX_DEMO_SECRET=SECRET.decode())
        config = self.root / 'policy.json'
        config.write_text(json.dumps({'max_requests': 5, 'history_seconds': 60}))
        script = str(ROOT / 'demo/fence_admin.py')

        def run(*args, confirm=True, secret=SECRET):
            cmd = [sys.executable, script, '--fence', self.fence_path, '--config', str(config)]
            if confirm:
                cmd.append('--confirm-offline')
            cmd.append(args[0])
            result = subprocess.run(cmd, env=dict(env, ARCHX_DEMO_SECRET=secret.decode()),
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    text=True, timeout=60)
            self.assertNotIn(secret.decode(), result.stdout + result.stderr)
            self.assertNotIn(dsn, result.stdout + result.stderr)
            self.assertNotIn(str(self.root), result.stdout + result.stderr)
            return result
        self.assertEqual(run('show', confirm=False).returncode, 0)
        self.assertIn('epoch=-1', run('show', confirm=False).stdout)
        self.assertEqual(run('verify', confirm=False).returncode, 0)
        # State-changing actions demand the offline confirmation.
        self.assertNotEqual(run('advance', confirm=False).returncode, 0)
        self.assertEqual(run('bind').returncode, 0)
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')
        self.assertEqual(run('advance').returncode, 0)
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'storage_error')
        self.assertEqual(run('resync').returncode, 0)
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')
        self.assertEqual(run('verify', confirm=False).returncode, 0)
        self.assertNotEqual(run('show', confirm=False, secret=b'x' * 32).returncode, 0)


if __name__ == '__main__':
    unittest.main(verbosity=2)
