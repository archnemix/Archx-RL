"""Synthetic subprocess lifecycle of the experimental offline SQLite CLI."""
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'demo'))
from engine import policy
from replay import SQLiteReplay
from signal_validation import synthetic_signal
from sqlite_engine import EXPECTED_SCHEMA, SQLiteEngine, persistent_checks

SECRET = b'synthetic-admin-cli-secret-at-least-32-bytes'
PEER = '192.0.2.78'
BODY = {'signals': {'machine_id': synthetic_signal('machine_id', 'admin-cli')}}


class SQLiteAdminTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.anchor_dir = self.root / 'anchor'
        self.anchor_dir.mkdir(mode=0o700)
        self.source, self.backup = self.root / 'db', self.root / 'backup'
        self.destination, self.anchor = self.root / 'restored', self.anchor_dir / 'anchor'
        self.old_path, self.new_path = self.root / 'old.json', self.root / 'new.json'
        self.old_path.write_text(json.dumps({'max_requests': 3, 'history_seconds': 60}))
        self.new_path.write_text(json.dumps({'max_requests': 2, 'history_seconds': 60}))
        self.old = policy(override={'max_requests': 3, 'history_seconds': 60})
        self.new = policy(override={'max_requests': 2, 'history_seconds': 60})
        self.engine = SQLiteEngine(self.source, self.old, SECRET, open_mode='create-new')

    def call(self, config, action, *args, offline=True, secret=SECRET):
        env = dict(os.environ, ARCHX_DEMO_SECRET=secret.decode())
        cmd = [sys.executable, str(ROOT / 'demo/sqlite_admin.py')]
        if offline: cmd.append('--confirm-offline')
        cmd += ['--config', str(config), action, *map(str, args)]
        result = subprocess.run(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=20)
        self.assertNotIn(secret.decode(), result.stdout + result.stderr)
        self.assertNotIn(str(self.root), result.stdout + result.stderr)
        return result.returncode

    def test_quarantine_backup_and_restore_requires_explicit_bounds(self):
        manifest = self.root / 'manifest'
        self.assertEqual(self.call(self.old_path, 'quarantine-backup', '--db', self.source,
                                   '--backup', self.backup, '--manifest', manifest), 0)
        self.assertTrue(self.backup.exists())
        self.assertTrue(manifest.exists())
        self.assertNotEqual(self.call(self.old_path, 'quarantine-restore', '--backup', self.backup,
                                      '--manifest', manifest, '--destination', self.destination), 0)
        self.assertFalse(self.destination.exists())

    def test_versioned_policy_cli_upgrade_and_authorized_rollback(self):
        from versioned_key_rotation import VersionedSQLiteEngine
        db = self.root / 'versioned'
        old = VersionedSQLiteEngine(db, self.old, SECRET, key_version='v1', open_mode='create-new')
        nonce = SQLiteReplay(old, initialize=True).issue(PEER)
        self.assertEqual(old.check(BODY, PEER)['decision'], 'allow')
        command = ('--db', db, '--target-config', self.new_path)
        self.assertNotEqual(self.call(self.old_path, 'policy', *command), 0)
        self.assertNotEqual(self.call(self.old_path, 'policy', *command, '--key-version', 'v2'), 0)
        wrong = self.root / 'wrong.json'
        wrong.write_text(json.dumps({'max_requests': 7, 'history_seconds': 60}))

        def snapshot():
            with sqlite3.connect(db) as con:
                return (tuple(con.execute('SELECT name,value FROM meta ORDER BY name')),
                        tuple(con.execute('SELECT * FROM windows ORDER BY 1')))

        intact = snapshot()
        self.assertNotEqual(self.call(wrong, 'policy', *command, '--key-version', 'v1'), 0)
        self.assertNotEqual(self.call(self.old_path, 'policy', *command, '--key-version', 'v1',
                                      secret=b'x' * 32), 0)
        self.assertEqual(snapshot(), intact)
        self.assertEqual(self.call(self.old_path, 'policy', *command, '--key-version', 'v1'), 0)
        self.assertEqual(old.check(BODY, PEER)['decision'], 'storage_error')
        current = VersionedSQLiteEngine(db, self.new, SECRET, key_version='v1', open_mode='open-existing')
        self.assertTrue(SQLiteReplay(current).consume(nonce, PEER))
        self.assertEqual(current.check(BODY, PEER)['decision'], 'allow')
        self.assertEqual(current.check(BODY, PEER)['decision'], 'rate_limited')
        rollback = ('--db', db, '--target-config', self.old_path, '--key-version', 'v1')
        self.assertNotEqual(self.call(self.new_path, 'policy', *rollback), 0)
        self.assertEqual(self.call(self.new_path, 'policy', *rollback, '--allow-weakening'), 0)
        restored = VersionedSQLiteEngine(db, self.old, SECRET, key_version='v1', open_mode='open-existing')
        self.assertFalse(SQLiteReplay(restored).consume(nonce, PEER))
        self.assertEqual(restored.check(BODY, PEER)['decision'], 'rate_limited')
        with self.assertRaises(ValueError):
            VersionedSQLiteEngine(db, self.old, SECRET, key_version='v2', open_mode='open-existing')

    def test_policy_cli_refuses_mismatched_policy_and_schema_store(self):
        wrong = self.root / 'wrong.json'
        wrong.write_text(json.dumps({'max_requests': 7, 'history_seconds': 60}))

        def metadata(path):
            with sqlite3.connect(path) as con:
                return dict(con.execute('SELECT name,value FROM meta'))

        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')
        before = metadata(self.source)
        # A current-policy configuration that does not match the store is
        # refused without mutating quota, replay or metadata.
        self.assertNotEqual(self.call(wrong, 'policy', '--db', self.source,
                                     '--target-config', self.new_path), 0)
        self.assertEqual(metadata(self.source), before)
        self.assertEqual(SQLiteEngine(self.source, self.old, SECRET).check(
            BODY, PEER)['decision'], 'allow')
        # Schema 2 is not a declared pair for the policy subcommand, with or
        # without an explicit key version.
        historical = self.root / 'schema2.sqlite'
        with sqlite3.connect(historical) as con:
            for sql in EXPECTED_SCHEMA.values():
                con.execute(sql)
            checks = persistent_checks(SECRET, self.old)
            checks['schema'] = '2'
            checks['policy_check'] = hashlib.sha256(json.dumps(
                self.old, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
            con.executemany('INSERT INTO meta(name,value) VALUES(?,?)', checks.items())
        os.chmod(historical, 0o600)
        before_historical = metadata(historical)
        for extra in ((), ('--key-version', 'v1')):
            with self.subTest(extra=extra):
                self.assertNotEqual(self.call(self.old_path, 'policy', '--db', historical,
                                             '--target-config', self.new_path, *extra), 0)
                self.assertEqual(metadata(historical), before_historical)
        # The matched schema-3 store still accepts an explicit transition, and
        # the charges recorded before every refused attempt remain enforced.
        self.assertEqual(self.call(self.old_path, 'policy', '--db', self.source,
                                   '--target-config', self.new_path), 0)
        with self.assertRaises(ValueError):
            SQLiteEngine(self.source, self.old, SECRET)
        self.assertEqual(SQLiteEngine(self.source, self.new, SECRET).check(
            BODY, PEER)['decision'], 'rate_limited')

    def test_policy_freeze_restore_restart_rollback_and_stale_refusal(self):
        self.assertEqual(self.engine.check(BODY, PEER)['decision'], 'allow')
        replay = SQLiteReplay(self.engine, initialize=True)
        pending, used = replay.issue(PEER), replay.issue(PEER)
        self.assertTrue(replay.consume(used, PEER))
        self.assertNotEqual(self.call(self.old_path, 'policy', '--db', self.source, '--target-config', self.new_path, offline=False), 0)
        self.assertNotEqual(self.call(self.old_path, 'policy', '--db', self.source, '--target-config', self.new_path, secret=b'x'*32), 0)
        self.assertEqual(self.call(self.old_path, 'policy', '--db', self.source, '--target-config', self.new_path), 0)
        with self.assertRaises(ValueError): SQLiteEngine(self.source, self.old, SECRET)
        self.assertEqual(self.call(self.new_path, 'freeze', '--db', self.source, '--backup', self.backup, '--anchor', self.anchor), 0)
        self.assertNotEqual(self.call(self.old_path, 'restore', '--backup', self.backup, '--anchor', self.anchor, '--destination', self.destination), 0)
        self.assertFalse(self.destination.exists())
        self.assertEqual(self.call(self.new_path, 'restore', '--backup', self.backup, '--anchor', self.anchor, '--destination', self.destination), 0)
        self.assertEqual(self.call(self.new_path, 'resume', '--db', self.destination, '--anchor', self.anchor), 0)
        restored = SQLiteEngine(self.destination, self.new, SECRET)
        replay = SQLiteReplay(restored)
        self.assertFalse(replay.consume(used, PEER))
        self.assertTrue(replay.consume(pending, PEER))
        self.assertEqual(restored.check(BODY, PEER)['decision'], 'allow')
        self.assertNotEqual(self.call(self.new_path, 'policy', '--db', self.destination, '--target-config', self.old_path), 0)
        self.assertEqual(self.call(self.new_path, 'policy', '--db', self.destination, '--target-config', self.old_path, '--allow-weakening'), 0)
        rolled = SQLiteEngine(self.destination, self.old, SECRET)
        self.assertFalse(SQLiteReplay(rolled).consume(pending, PEER))
        self.assertEqual(rolled.check(BODY, PEER)['decision'], 'allow')
        self.assertEqual(rolled.check(BODY, PEER)['decision'], 'rate_limited')
        self.assertNotEqual(self.call(self.new_path, 'restore', '--backup', self.backup, '--anchor', self.anchor, '--destination', self.root / 'stale'), 0)
        self.assertFalse((self.root / 'stale').exists())


if __name__ == '__main__': unittest.main(verbosity=2)
