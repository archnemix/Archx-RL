"""Opt-in real five-minute stale-restore quarantine with synthetic state."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'demo'))
from engine import policy
from replay import SQLiteReplay
from signal_validation import synthetic_signal
from sqlite_engine import SQLiteEngine

SECRET = b'synthetic-quarantine-e2e-secret-32-bytes-minimum'
PEER = '192.0.2.93'
BODY = {'signals': {'machine_id': synthetic_signal('machine_id', 'quarantine-e2e')}}


@unittest.skipUnless(os.environ.get('ARCHX_RUN_LONG_QUARANTINE') == '1', 'five-minute quarantine fixture not enabled')
class QuarantineEndToEndTests(unittest.TestCase):
    def test_stale_backup_interruption_and_full_real_quarantine(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            database, backup, manifest, restored = (root / name for name in ('db', 'backup', 'manifest', 'restored'))
            config = root / 'policy.json'
            config.write_text(json.dumps({'max_requests': 1, 'window_seconds': 300, 'history_seconds': 60}))
            settings = policy(override={'max_requests': 1, 'window_seconds': 300, 'history_seconds': 60})
            engine = SQLiteEngine(database, settings, SECRET, open_mode='create-new')
            replay = SQLiteReplay(engine, ttl=120, initialize=True)
            nonce = replay.issue(PEER)
            env = dict(os.environ, ARCHX_DEMO_SECRET=SECRET.decode())
            common = [sys.executable, str(ROOT / 'demo/sqlite_admin.py'), '--confirm-offline', '--config', str(config)]
            create = subprocess.run(common + ['quarantine-backup', '--db', str(database), '--backup', str(backup), '--manifest', str(manifest)],
                                    env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
            self.assertEqual(create.returncode, 0)
            self.assertTrue(replay.consume(nonce, PEER))
            self.assertEqual(engine.check(BODY, PEER)['decision'], 'allow')
            self.assertEqual(engine.check(BODY, PEER)['decision'], 'rate_limited')
            # Simulate a fully drained outage: no source workers are used after this point.
            restore = common + ['quarantine-restore', '--backup', str(backup), '--manifest', str(manifest),
                                '--destination', str(restored), '--confirm-bounds']
            interrupted = subprocess.Popen(restore, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                self.assertIn(b'full uninterrupted quarantine', interrupted.stdout.readline())
                interrupted.terminate(); interrupted.communicate(timeout=10)
            finally:
                if interrupted.poll() is None: interrupted.kill(); interrupted.communicate(timeout=10)
            self.assertFalse(restored.exists())
            start = time.monotonic()
            completed = subprocess.run(restore, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=330)
            elapsed = time.monotonic() - start
            self.assertEqual(completed.returncode, 0)
            self.assertGreaterEqual(elapsed, 300)
            self.assertNotIn(SECRET, completed.stdout + completed.stderr)
            self.assertNotIn(str(root).encode(), completed.stdout + completed.stderr)
            engine = SQLiteEngine(restored, settings, SECRET)
            self.assertFalse(SQLiteReplay(engine).consume(nonce, PEER))
            self.assertEqual(engine.check(BODY, PEER)['decision'], 'allow')
            self.assertEqual(engine.check(BODY, PEER)['decision'], 'rate_limited')


if __name__ == '__main__': unittest.main(verbosity=2)
