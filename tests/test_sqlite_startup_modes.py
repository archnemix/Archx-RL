"""Synthetic restart/initialization safety checks for the demo SQLite service."""
import contextlib
from concurrent.futures import ThreadPoolExecutor
import io
import importlib.util
import multiprocessing
import os
import sqlite3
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
from replay import SQLiteReplay, ReplayUnavailable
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

    def test_running_engine_rejects_replaced_database_with_matching_metadata(self):
        engine = SQLiteEngine(self.path, self.settings, SECRET, open_mode='create-new', clock=lambda: 1000)
        self.assertEqual(engine.check(REQUEST, '192.0.2.1')['decision'], 'allow')
        replacement = self.path.with_name('replacement.sqlite')
        SQLiteEngine(replacement, self.settings, SECRET, open_mode='create-new', clock=lambda: 1000)
        os.replace(replacement, self.path)
        self.assertEqual(engine.check(REQUEST, '192.0.2.1')['decision'], 'storage_error')
        self.assertEqual(engine.reject_malformed('192.0.2.1')['decision'], 'storage_error')
        # A fresh process has no independent freshness anchor: this deliberately
        # demonstrates that runtime identity checking does not solve rollback.
        reopened = SQLiteEngine(self.path, self.settings, SECRET, clock=lambda: 1000)
        self.assertEqual(reopened.check(REQUEST, '192.0.2.1')['decision'], 'allow')

    def test_replay_rejects_replaced_database(self):
        engine = SQLiteEngine(self.path, self.settings, SECRET, open_mode='create-new', clock=lambda: 1000)
        replay = SQLiteReplay(engine, initialize=True)
        token = replay.issue('192.0.2.1')
        replacement = self.path.with_name('replacement.sqlite')
        fresh = SQLiteEngine(replacement, self.settings, SECRET, open_mode='create-new', clock=lambda: 1000)
        SQLiteReplay(fresh, initialize=True)
        os.replace(replacement, self.path)
        with self.assertRaises(ReplayUnavailable): replay.consume(token, '192.0.2.1')
        with self.assertRaises(ReplayUnavailable): replay.issue('192.0.2.1')
        with self.assertRaises(ReplayUnavailable): replay.cleanup_expired()

    def test_running_engine_rejects_missing_and_symlinked_path(self):
        engine = SQLiteEngine(self.path, self.settings, SECRET, open_mode='create-new')
        backup = self.path.with_name('original.sqlite')
        self.path.rename(backup)
        self.assertEqual(engine.check(REQUEST, '192.0.2.1')['decision'], 'storage_error')
        self.path.symlink_to(backup.name)
        self.assertEqual(engine.reject_malformed('192.0.2.1')['decision'], 'storage_error')
        self.assertTrue(self.path.is_symlink())

    def test_running_engine_rejects_changed_permissions_and_fifo(self):
        engine = SQLiteEngine(self.path, self.settings, SECRET, open_mode='create-new')
        self.path.chmod(0o644)
        self.assertEqual(engine.check(REQUEST, '192.0.2.1')['decision'], 'storage_error')
        self.path.chmod(0o600)
        self.assertEqual(engine.check(REQUEST, '192.0.2.1')['decision'], 'allow')
        self.path.unlink()
        os.mkfifo(self.path, 0o600)
        self.assertEqual(engine.reject_malformed('192.0.2.1')['decision'], 'storage_error')

    def test_replacement_after_connection_is_rejected_under_writer_lock(self):
        engine = SQLiteEngine(self.path, self.settings, SECRET, open_mode='create-new')
        replacement = self.path.with_name('replacement.sqlite')
        SQLiteEngine(replacement, self.settings, SECRET, open_mode='create-new')
        con = engine.connect()
        try:
            os.replace(replacement, self.path)
            with self.assertRaises(sqlite3.DatabaseError):
                engine._begin_writer(con)
            con.rollback()
        finally:
            con.close()
        reopened = SQLiteEngine(self.path, self.settings, SECRET)
        self.assertEqual(reopened.check(REQUEST, '192.0.2.1')['decision'], 'allow')

    def test_replacement_between_check_and_connect_closes_connection(self):
        engine = SQLiteEngine(self.path, self.settings, SECRET, open_mode='create-new')
        replacement = self.path.with_name('replacement.sqlite')
        SQLiteEngine(replacement, self.settings, SECRET, open_mode='create-new')
        real_connect = sqlite3.connect
        opened = []
        def swap_and_open(*args, **kwargs):
            os.replace(replacement, self.path)
            con = real_connect(*args, **kwargs)
            opened.append(con)
            return con
        with patch('sqlite_engine.sqlite3.connect', side_effect=swap_and_open):
            with self.assertRaises(sqlite3.DatabaseError):
                engine.connect()
        self.assertEqual(len(opened), 1)
        with self.assertRaises(sqlite3.ProgrammingError):
            opened[0].execute('SELECT 1')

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

    @unittest.skipUnless(importlib.util.find_spec('nacl'), 'PyNaCl not installed')
    def test_server_replay_initialization_restart_and_missing_state(self):
        self.start_server('--db', str(self.path), '--initialize-db')
        with patch.object(server, 'read_key', return_value=b'k' * 32):
            args = ('--db', str(self.path), '--sealed-private-key', 'synthetic-key')
            with self.assertRaises(SystemExit): self.start_server(*args)
            self.start_server(*args, '--initialize-replay')
            nonce = FakeServer.last.replay.issue('192.0.2.1')
            self.start_server(*args)
            self.assertTrue(FakeServer.last.replay.consume(nonce, '192.0.2.1'))
            with sqlite3.connect(self.path) as db:
                db.execute('DROP TABLE replay_challenges_v1')
                db.execute("DELETE FROM meta WHERE name='replay_schema_v1'")
            with self.assertRaises(SystemExit): self.start_server(*args)
        with sqlite3.connect(self.path) as db:
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='replay_challenges_v1'").fetchone())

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
