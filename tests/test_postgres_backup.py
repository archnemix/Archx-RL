"""Synthetic tests for the fenced PostgreSQL backup and freshness restore.

Real database tests require an explicitly enabled disposable fixture. Never
point them at a real database: the tests delete and modify fixture state.
"""
import hashlib
import hmac
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'demo'), str(ROOT / 'tools')]
from engine import policy
from postgres_backup import _DOMAIN, create_backup, restore_backup
from postgres_engine import PostgresEngine, PostgresReplay, initialize
from signal_validation import synthetic_signal

SECRET = b'synthetic-postgres-backup-key-at-least-32-bytes'
SETTINGS = policy(override={'max_requests': 5, 'history_seconds': 60})
BODY = {'signals': {'machine_id': synthetic_signal('machine_id', 'postgres-backup')}}
PEER = '192.0.2.44'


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
class PostgresBackupTests(unittest.TestCase):
    def setUp(self):
        with connect() as db:
            db.execute('DROP SCHEMA IF EXISTS archx_experimental_v1 CASCADE')
        initialize(connect, SECRET, SETTINGS)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.backup, self.manifest = self.root / 'backup', self.root / 'manifest'
        self.engine = PostgresEngine(connect, SETTINGS, SECRET)

    def tearDown(self):
        with connect() as db:
            db.execute('DROP SCHEMA IF EXISTS archx_experimental_v1 CASCADE')

    def restore(self, **kwargs):
        return restore_backup(kwargs.pop('connect', connect), kwargs.pop('secret', SECRET),
                              kwargs.pop('settings', SETTINGS), self.backup, self.manifest,
                              **kwargs)

    def damage(self):
        # Direct SQL damage, like an operator mistake: it does not touch the
        # guard last_time that the restore freshness check compares.
        with connect() as db:
            db.execute('DELETE FROM archx_experimental_v1.windows')
            db.execute("UPDATE archx_experimental_v1.meta SET value='damaged' WHERE name='policy_check'")
            db.execute('DELETE FROM archx_experimental_v1.replay_challenges_v1')

    def meta(self):
        with connect() as db:
            return dict(db.execute('SELECT name,value FROM archx_experimental_v1.meta').fetchall())

    def remark(self, mutate):
        """Rewrite backup and manifest with the test secret after mutation."""
        payload = json.loads(self.backup.read_bytes())
        mutate(payload)
        data = json.dumps(payload, sort_keys=True, separators=(',', ':')).encode('utf-8')
        self.backup.write_bytes(data)
        digest = hashlib.sha256(data).hexdigest()
        tag = hmac.new(SECRET, _DOMAIN + bytes.fromhex(digest), hashlib.sha256).hexdigest()
        self.manifest.write_text(json.dumps({'version': 1, 'sha256': digest, 'tag': tag},
                                            sort_keys=True, separators=(',', ':')))

    def test_backup_restore_preserves_quota_and_replay_after_row_damage(self):
        replay = PostgresReplay(self.engine)
        pending, used = replay.issue(PEER), replay.issue(PEER)
        self.assertTrue(replay.consume(used, PEER))
        for _ in range(5):
            self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')
        create_backup(self.engine, self.backup, self.manifest)
        self.damage()
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'storage_error')
        self.restore()
        # The pre-backup instance fails closed on the advanced generation.
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'storage_error')
        restored = PostgresReplay(PostgresEngine(connect, SETTINGS, SECRET))
        # Five charges were recorded before the backup; the sixth is refused.
        self.assertEqual(PostgresEngine(connect, SETTINGS, SECRET).check(BODY, PEER)['decision'],
                         'rate_limited')
        self.assertFalse(restored.consume(used, PEER))
        self.assertTrue(restored.consume(pending, PEER))
        self.assertFalse(PostgresReplay(PostgresEngine(connect, SETTINGS, SECRET)).consume(pending, PEER))

    def test_intervening_operation_refuses_restore(self):
        create_backup(self.engine, self.backup, self.manifest)
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')
        before = self.meta()
        with self.assertRaises(sqlite3.DatabaseError):
            self.restore()
        self.assertEqual(self.meta(), before)
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')

    def test_wrong_secret_policy_schema_and_missing_files_refused(self):
        create_backup(self.engine, self.backup, self.manifest)
        before = self.meta()
        with self.assertRaisesRegex(ValueError, 'authentication'):
            self.restore(secret=b'x' * 32)
        with self.assertRaisesRegex(ValueError, 'secret, policy or schema'):
            self.restore(settings=policy(override={'max_requests': 7, 'history_seconds': 60}))
        with self.assertRaisesRegex(ValueError, 'secret, policy or schema'):
            self.restore(schema_version=2)
        with self.assertRaises((ValueError, OSError)):
            restore_backup(connect, SECRET, SETTINGS, self.backup, self.root / 'missing-manifest')
        with self.assertRaises((ValueError, OSError)):
            restore_backup(connect, SECRET, SETTINGS, self.root / 'missing-backup', self.manifest)
        self.assertEqual(self.meta(), before)
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')

    def test_corrupt_modified_and_tampered_backup_refused(self):
        create_backup(self.engine, self.backup, self.manifest)
        original = self.backup.read_bytes()
        self.backup.write_bytes(original[:len(original) // 2])
        with self.assertRaisesRegex(ValueError, 'authentication'):
            self.restore()
        self.backup.write_bytes(original + b'changed')
        with self.assertRaisesRegex(ValueError, 'authentication'):
            self.restore()
        self.backup.write_bytes(original)
        manifest = json.loads(self.manifest.read_bytes())
        manifest['version'] = True
        self.manifest.write_text(json.dumps(manifest))
        with self.assertRaisesRegex(ValueError, 'authentication'):
            self.restore()

    def test_foreign_cluster_identity_dump_refused(self):
        create_backup(self.engine, self.backup, self.manifest)
        self.damage()
        def foreign(payload):
            payload['identity']['system'] = '998877665544332211'
            payload['meta']['cluster_system'] = '998877665544332211'
            for row in payload['rows']['meta']:
                if row[0] == 'cluster_system':
                    row[1] = '998877665544332211'
        self.remark(foreign)
        with self.assertRaisesRegex(sqlite3.DatabaseError, 'target mismatch'):
            self.restore()
        self.assertEqual(self.meta()['policy_check'], 'damaged')

    def test_stale_guard_time_dump_refused(self):
        create_backup(self.engine, self.backup, self.manifest)
        self.damage()
        def stale(payload):
            payload['last_time'] = payload['last_time'] + 1
            payload['rows']['guard'][0][1] = payload['last_time']
        self.remark(stale)
        with self.assertRaisesRegex(sqlite3.DatabaseError, 'changed since backup'):
            self.restore()
        self.assertEqual(self.meta()['policy_check'], 'damaged')

    def test_altered_schema_inventory_refused_then_recovered(self):
        create_backup(self.engine, self.backup, self.manifest)
        self.damage()
        with connect() as db:
            db.execute('CREATE TABLE archx_experimental_v1.unexpected(value TEXT)')
        with self.assertRaises(sqlite3.DatabaseError):
            self.restore()
        self.assertEqual(self.meta()['policy_check'], 'damaged')
        with connect() as db:
            db.execute('DROP TABLE archx_experimental_v1.unexpected')
        self.restore()
        self.assertNotEqual(self.meta()['policy_check'], 'damaged')
        self.assertEqual(PostgresEngine(connect, SETTINGS, SECRET).check(BODY, PEER)['decision'], 'allow')

    def test_lost_commit_response_is_ambiguous_and_retry_refused(self):
        replay = PostgresReplay(self.engine)
        pending = replay.issue(PEER)
        create_backup(self.engine, self.backup, self.manifest)
        self.damage()

        class LostResponse:
            def __init__(self): self.connection = connect()
            def __getattr__(self, name): return getattr(self.connection, name)
            def commit(self):
                self.connection.commit()
                raise ConnectionError('synthetic lost restore commit response')

        with self.assertRaises(sqlite3.DatabaseError):
            restore_backup(LostResponse, SECRET, SETTINGS, self.backup, self.manifest)
        # The commit actually succeeded: state is restored with a new
        # generation, and the freshness check refuses a blind retry.
        restored = PostgresEngine(connect, SETTINGS, SECRET)
        self.assertEqual(restored.check(BODY, PEER)['decision'], 'allow')
        with self.assertRaises(sqlite3.DatabaseError):
            self.restore()

    def test_failed_restore_rolls_back_and_allows_retry(self):
        create_backup(self.engine, self.backup, self.manifest)
        self.damage()
        before_guard = self.meta()

        class Faulty:
            def __init__(self): self.connection = connect()
            def __getattr__(self, name): return getattr(self.connection, name)
            @staticmethod
            def _fault(sql):
                if sql.startswith('INSERT INTO archx_experimental_v1.meta'):
                    raise RuntimeError('synthetic restore fault')
            def execute(self, sql, *args):
                self._fault(sql)
                return self.connection.execute(sql, *args)
            def cursor(self):
                # _Connection.executemany uses raw.cursor().executemany, so the
                # cursor itself must carry the injected fault.
                connection, raw_cursor = self.connection, self.connection.cursor()

                class FaultyCursor:
                    def execute(self, sql, *args):
                        Faulty._fault(sql)
                        return raw_cursor.execute(sql, *args)
                    def executemany(self, sql, *args):
                        Faulty._fault(sql)
                        return raw_cursor.executemany(sql, *args)
                    def __getattr__(self, name): return getattr(raw_cursor, name)
                return FaultyCursor()

        with self.assertRaises(sqlite3.DatabaseError):
            restore_backup(Faulty, SECRET, SETTINGS, self.backup, self.manifest)
        self.assertEqual(self.meta(), before_guard)
        with connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM archx_experimental_v1.windows').fetchone(), (0,))
        # The refusal left the freshness marker intact, so a clean retry works.
        self.restore()
        self.assertNotEqual(self.meta()['policy_check'], 'damaged')
        self.assertEqual(PostgresEngine(connect, SETTINGS, SECRET).check(BODY, PEER)['decision'], 'allow')

    def test_backup_refuses_altered_schema_without_creating_files(self):
        with connect() as db:
            db.execute('CREATE TABLE archx_experimental_v1.unexpected(value TEXT)')
        with self.assertRaises(sqlite3.DatabaseError):
            create_backup(self.engine, self.backup, self.manifest)
        self.assertFalse(self.backup.exists())
        self.assertFalse(self.manifest.exists())

    def test_schema_v2_restore_requires_intact_constraints(self):
        with connect() as db:
            db.execute('DROP SCHEMA archx_experimental_v1 CASCADE')
        initialize(connect, SECRET, SETTINGS, schema_version=2)
        engine = PostgresEngine(connect, SETTINGS, SECRET, schema_version=2)
        self.assertEqual(engine.check(BODY, PEER)['decision'], 'allow')
        create_backup(engine, self.backup, self.manifest)
        self.damage()
        with connect() as db:
            db.execute('ALTER TABLE archx_experimental_v1.windows DROP CONSTRAINT windows_count_nonnegative')
        with self.assertRaises(sqlite3.DatabaseError):
            self.restore(schema_version=2)
        with connect() as db:
            db.execute('ALTER TABLE archx_experimental_v1.windows '
                       'ADD CONSTRAINT windows_count_nonnegative CHECK (count >= 0)')
        self.restore(schema_version=2)
        self.assertEqual(PostgresEngine(connect, SETTINGS, SECRET, schema_version=2).check(
            BODY, PEER)['decision'], 'allow')

    def test_cli_backup_restore_roundtrip_and_mismatch_refusals(self):
        dsn = (f"host={os.environ.get('ARCHX_TEST_POSTGRES_SOCKET')} dbname=postgres user=postgres"
               if os.environ.get('ARCHX_TEST_POSTGRES_SOCKET') else
               f"host=127.0.0.1 port={int(os.environ.get('ARCHX_TEST_POSTGRES_PORT', '5432'))} "
               'dbname=archx_test user=archx_test password=synthetic-test-only')
        env = dict(os.environ, ARCHX_POSTGRES_DSN=dsn, ARCHX_DEMO_SECRET=SECRET.decode())
        config = self.root / 'policy.json'
        config.write_text(json.dumps({'max_requests': 5, 'history_seconds': 60}))
        script = str(ROOT / 'demo/postgres_backup_admin.py')
        tail = ['--config', str(config), '--backup', str(self.backup), '--manifest', str(self.manifest)]

        def run(*args, offline=True, secret=SECRET):
            cmd = [sys.executable, script] + (['--confirm-offline'] if offline else []) + tail + list(args)
            result = subprocess.run(cmd, env=dict(env, ARCHX_DEMO_SECRET=secret.decode()),
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30)
            self.assertNotIn(secret.decode(), result.stdout + result.stderr)
            self.assertNotIn(dsn, result.stdout + result.stderr)
            self.assertNotIn(str(self.root), result.stdout + result.stderr)
            return result.returncode

        replay = PostgresReplay(self.engine)
        pending = replay.issue(PEER)
        for _ in range(5):
            self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')
        self.assertNotEqual(run('backup', offline=False), 0)
        self.assertNotEqual(run('restore'), 0)
        self.assertFalse(self.backup.exists())
        self.assertEqual(run('backup'), 0)
        self.assertTrue(self.backup.exists() and self.manifest.exists())
        self.assertNotEqual(run('restore', secret=b'x' * 32), 0)
        self.damage()
        self.assertEqual(run('restore'), 0)
        restored = PostgresReplay(PostgresEngine(connect, SETTINGS, SECRET))
        self.assertEqual(PostgresEngine(connect, SETTINGS, SECRET).check(BODY, PEER)['decision'],
                         'rate_limited')
        self.assertTrue(restored.consume(pending, PEER))


if __name__ == '__main__':
    unittest.main(verbosity=2)
