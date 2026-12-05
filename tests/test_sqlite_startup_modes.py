"""Synthetic restart/initialization safety checks for the demo SQLite service."""
import contextlib
from concurrent.futures import ThreadPoolExecutor
import io
import multiprocessing
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'demo'))
import server
from engine import policy
from sqlite_engine import SQLiteEngine
from versioned_key_rotation import VersionedSQLiteEngine
from signal_validation import synthetic_signal

SECRET = b'synthetic-startup-secret-at-least-32-bytes'
REQUEST = {'signals': {'machine_id': synthetic_signal('machine_id', 'startup-mode')}}


def exit_before_initialization(path):
    # The real constructor has created the file, but no SQLite schema exists.
    with patch.object(SQLiteEngine, '_initialize', side_effect=lambda created: os._exit(71)):
        SQLiteEngine(path, policy(), SECRET, open_mode='create-new')
    os._exit(72)


class FakeServer:
    last = None

    def __init__(self, address, handler, **kwargs):
        FakeServer.last = self

    def serve_forever(self, **kwargs):
        pass

    def server_close(self):
        pass


class StartupModesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / 'state.sqlite'
        self.addCleanup(self.temp.cleanup)
        self.settings = policy(override={'max_requests': 1, 'window_seconds': 3600})

    def start_server(self, *args):
        with patch.object(sys, 'argv', ['server.py', *args]), \
                patch.dict(os.environ, {'ARCHX_DEMO_SECRET': SECRET.decode()}, clear=True), \
                patch.object(server, 'BoundedDemoServer', FakeServer), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return server.main()

    def test_missing_database_cannot_be_opened_or_silently_created(self):
        with self.assertRaises(FileNotFoundError):
            SQLiteEngine(self.path, self.settings, SECRET)
        with self.assertRaises(FileNotFoundError):
            SQLiteEngine(self.path, self.settings, SECRET, open_mode='open-existing')
        self.assertFalse(self.path.exists())
        with self.assertRaises(SystemExit) as error:
            self.start_server('--db', str(self.path))
        self.assertEqual(error.exception.code, 2)
        self.assertFalse(self.path.exists())
        with self.assertRaises(SystemExit):
            self.start_server('--initialize-db')

    def test_create_new_rejects_existing_or_stray_sidecars(self):
        for suffix in ('-wal', '-shm', '-journal'):
            sidecar = Path(str(self.path) + suffix)
            sidecar.touch()
            with self.subTest(suffix=suffix), self.assertRaises(ValueError):
                SQLiteEngine(self.path, self.settings, SECRET, open_mode='create-new')
            self.assertFalse(self.path.exists())
            sidecar.unlink()
        engine = SQLiteEngine(self.path, self.settings, SECRET, open_mode='create-new', clock=lambda: 1000)
        self.assertEqual(engine.check(REQUEST, '192.0.2.1')['decision'], 'allow')
        with self.assertRaises(FileExistsError):
            SQLiteEngine(self.path, self.settings, SECRET, open_mode='create-new')
        with self.assertRaises(ValueError):
            SQLiteEngine(self.path, policy('hard'), SECRET, open_mode='open-existing')
        restarted = SQLiteEngine(self.path, self.settings, SECRET, open_mode='open-existing', clock=lambda: 1000)
        self.assertEqual(restarted.check(REQUEST, '192.0.2.1')['decision'], 'rate_limited')
        with self.assertRaises(ValueError):
            SQLiteEngine(self.path, self.settings, SECRET, open_mode='typo')

    def test_lost_database_fails_on_restart_instead_of_resetting(self):
        engine = SQLiteEngine(self.path, self.settings, SECRET, open_mode='create-new', clock=lambda: 1000)
        self.assertEqual(engine.check(REQUEST, '192.0.2.1')['decision'], 'allow')
        self.path.unlink()
        with self.assertRaises(FileNotFoundError):
            SQLiteEngine(self.path, self.settings, SECRET, clock=lambda: 1000)
        self.assertFalse(self.path.exists())

    def test_simultaneous_create_new_only_one_succeeds(self):
        def create():
            try:
                SQLiteEngine(self.path, self.settings, SECRET, open_mode='create-new')
                return 'created'
            except (FileExistsError, ValueError):
                return 'rejected'
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: create(), range(8)))
        self.assertEqual(results.count('created'), 1)
        self.assertEqual(results.count('rejected'), 7)
        SQLiteEngine(self.path, self.settings, SECRET, open_mode='open-existing')

    def test_process_exit_during_first_initialization_fails_closed(self):
        ctx = multiprocessing.get_context('spawn')
        child = ctx.Process(target=exit_before_initialization, args=(self.path,))
        child.start()
        try:
            child.join(20)
            self.assertFalse(child.is_alive())
            self.assertEqual(child.exitcode, 71)
        finally:
            if child.is_alive():
                child.terminate()
                child.join(15)
        self.assertTrue(self.path.is_file())
        with self.assertRaises(ValueError):
            SQLiteEngine(self.path, policy(), SECRET)
        with self.assertRaises(FileExistsError):
            SQLiteEngine(self.path, policy(), SECRET, open_mode='create-new')

    def test_explicit_legacy_mode_still_creates_a_missing_database(self):
        SQLiteEngine(self.path, self.settings, SECRET, open_mode='create-or-open')
        self.assertTrue(self.path.is_file())

    def test_versioned_engine_can_use_explicit_modes(self):
        with self.assertRaises(FileNotFoundError):
            VersionedSQLiteEngine(self.path, self.settings, SECRET, key_version='v1')
        VersionedSQLiteEngine(self.path, self.settings, SECRET, key_version='v1', open_mode='create-new')
        with self.assertRaises(FileExistsError):
            VersionedSQLiteEngine(self.path, self.settings, SECRET, key_version='v1', open_mode='create-new')
        VersionedSQLiteEngine(self.path, self.settings, SECRET, key_version='v1', open_mode='open-existing')
        with self.assertRaises(ValueError):
            VersionedSQLiteEngine(self.path, self.settings, SECRET, key_version='v2', open_mode='open-existing')

    def test_server_explicit_initialize_and_restart(self):
        self.start_server('--db', str(self.path), '--initialize-db')
        self.assertTrue(self.path.is_file())
        engine = FakeServer.last.engine
        self.assertEqual(engine.check(REQUEST, '192.0.2.1')['decision'], 'allow')
        with self.assertRaises(SystemExit):
            self.start_server('--db', str(self.path), '--initialize-db')
        self.start_server('--db', str(self.path))
        restarted = FakeServer.last.engine
        self.assertEqual(restarted.check(REQUEST, '192.0.2.1')['decision'], 'allow')
        # The default policy permits five requests; restart must preserve the
        # earlier two charges rather than silently resetting the window.
        for _ in range(3):
            self.assertEqual(restarted.check(REQUEST, '192.0.2.1')['decision'], 'allow')
        self.assertEqual(restarted.check(REQUEST, '192.0.2.1')['decision'], 'rate_limited')


if __name__ == '__main__':
    unittest.main(verbosity=2)
