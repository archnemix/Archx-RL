#!/usr/bin/env python3
"""Real local Redis and SQLite tests; all identities and signals are synthetic."""
import http.client
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from wsgiref.simple_server import make_server

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'demo'))
sys.path.insert(0, str(ROOT / 'examples/python'))
from engine import policy
from frequency_worker import FrequencyWorker
from gated_wsgi import create_application, QuietHandler
from redis_frequency import RedisFrequencyIndex
from service import RequestService
from signal_validation import synthetic_signal
from sqlite_engine import SQLiteEngine
try:
    import redis
except ImportError:
    redis = None

BINARY = os.environ.get('ARCHX_TEST_REDIS_SERVER') or shutil.which('redis-server')
REQUIRED = os.environ.get('ARCHX_REQUIRE_REDIS_TESTS') == '1'
if REQUIRED and (not redis or not BINARY):
    raise SystemExit('Real Redis tests required: install redis-py and set ARCHX_TEST_REDIS_SERVER')
SECRET = b'synthetic-frequency-secret-32-bytes!!'


class InputTests(unittest.TestCase):
    def test_configuration_and_bad_identity(self):
        class Client:
            def eval(self, *args): return []
        for kwargs in ({'secret': b'short', 'namespace': 'test', 'threshold': 2},
                       {'secret': SECRET, 'namespace': '{bad}', 'threshold': 2},
                       {'secret': SECRET, 'namespace': 'test', 'threshold': True},
                       {'secret': SECRET, 'namespace': 'test', 'threshold': 2, 'window_seconds': 0}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError): RedisFrequencyIndex(Client(), **kwargs)
        index = RedisFrequencyIndex(Client(), secret=SECRET, namespace='test', threshold=2)
        for identity in ('', None, 'x' * 513, '\ud800'):
            with self.subTest(identity=identity), self.assertRaises(ValueError): index.token(identity)
        self.assertNotEqual(index.token('synthetic'), RedisFrequencyIndex(Client(), secret=SECRET, namespace='other', threshold=2).token('synthetic'))


@unittest.skipUnless(redis and BINARY, 'install redis-py and redis-server for real Redis tests')
class RedisTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.sock = str(Path(self.temp.name) / 'redis.sock')
        self.process = subprocess.Popen([BINARY, '--port', '0', '--unixsocket', self.sock, '--unixsocketperm', '700',
                                         '--save', '', '--appendonly', 'no', '--dir', self.temp.name],
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self.stop_redis)
        self.client = redis.Redis(unix_socket_path=self.sock, socket_connect_timeout=0.3, socket_timeout=0.3)
        self.addCleanup(self.client.close)
        deadline = time.monotonic() + 8
        while True:
            try:
                if self.client.ping(): break
            except redis.RedisError:
                if self.process.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError('Synthetic Redis failed to start') from None
                time.sleep(0.02)

    def stop_redis(self):
        if self.process.poll() is None:
            self.process.terminate()
            try: self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill(); self.process.wait(timeout=5)

    def index(self, **kwargs):
        return RedisFrequencyIndex(self.client, secret=SECRET, namespace='test', threshold=kwargs.pop('threshold', 3), **kwargs)

    def test_five_hour_window_threshold_privacy_and_bounds(self):
        index = self.index()
        self.assertEqual(index._window_ms, 5 * 60 * 60 * 1000)
        self.assertFalse(index.record('synthetic-alice'))
        self.assertFalse(index.record('synthetic-alice'))
        self.assertFalse(index.record('synthetic-bob'))
        self.assertEqual(index.frequent(), [])
        self.assertTrue(index.record('synthetic-alice'))
        self.assertEqual(index.frequent(), [index.token('synthetic-alice')])
        for _ in range(30): index.record('synthetic-alice')
        self.assertEqual(self.client.zcard(index._prefix + 'caller:' + index.token('synthetic-alice')), 3)
        keys = self.client.keys('*')
        self.assertTrue(all(b'synthetic-alice' not in k and b'synthetic-bob' not in k for k in keys))
        self.assertNotIn('synthetic-alice', repr(index.frequent()))
        self.assertGreater(self.client.pttl(index._index), 0)
        self.assertGreater(self.client.pttl(index._prefix + 'caller:' + index.token('synthetic-bob')), 0)
        for value in (0, 1001, True):
            with self.assertRaises(ValueError): index.frequent(limit=value)

    def test_true_sliding_window_and_expiry(self):
        index = self.index(window_seconds=1, threshold=2)
        index.record('alice'); self.assertTrue(index.record('alice'))
        self.assertEqual(index.frequent(), [index.token('alice')])
        time.sleep(1.1)
        self.assertEqual(index.frequent(), [])
        self.assertFalse(index.record('alice'))
        self.assertTrue(index.record('alice'))

    def test_concurrent_updates_and_configuration_mismatch(self):
        index = self.index(threshold=10)
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(index.record, ['synthetic-a'] * 40 + ['synthetic-b'] * 40))
        self.assertEqual(set(index.frequent()), {index.token('synthetic-a'), index.token('synthetic-b')})
        self.assertEqual(len(index.frequent(limit=1)), 1)
        with self.assertRaises(redis.ResponseError): self.index(threshold=11).record('synthetic-a')
        with self.assertRaises(redis.ResponseError):
            RedisFrequencyIndex(self.client, secret=b'another-synthetic-secret-32-bytes!', namespace='test', threshold=10).frequent()
        self.assertEqual(set(index.frequent()), {index.token('synthetic-a'), index.token('synthetic-b')})

    def test_http_sqlite_redis_outage_restart_and_gate_denial(self):
        index = self.index(threshold=2)
        db = Path(self.temp.name) / 'state.sqlite'
        settings = policy(override={'max_requests': 2})
        def new_gate(mode):
            engine = SQLiteEngine(db, settings, b'synthetic-persistent-secret-32-bytes', open_mode=mode)
            return RequestService(engine)
        def exercise(gate, worker, count):
            app = create_application(gate)
            def host(environ, start_response):
                response = app(environ, start_response)
                # Fixed synthetic host context for this fixture only; real hosts
                # must authenticate the principal independently of user inputs.
                worker.offer('synthetic-host-principal')
                return response
            server = make_server('127.0.0.1', 0, host, handler_class=QuietHandler)
            thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
            self.addCleanup(thread.join)
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            results = []
            for _ in range(count):
                body = json.dumps({'signals': {'machine_id': synthetic_signal('machine_id', 'http-redis')}})
                conn = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=3)
                try:
                    conn.request('POST', '/protected', body, {'Content-Type': 'application/json'})
                    response = conn.getresponse(); response.read(); results.append(response.status)
                finally: conn.close()
            return results
        gate = new_gate('create-new')
        worker = FrequencyWorker(index, max_pending=10)
        worker.start()
        self.addCleanup(lambda: worker.close(3))
        self.assertEqual(exercise(gate, worker, 2), [200, 200])
        self.assertTrue(worker.close(3))
        self.assertEqual(worker.snapshot()['delivered'], 2)
        self.assertEqual(index.frequent(), [index.token('synthetic-host-principal')])
        self.stop_redis()  # The worker fails, but cannot change the quota decision.
        offline_worker = FrequencyWorker(index, max_pending=10)
        offline_worker.start()
        self.addCleanup(lambda: offline_worker.close(3))
        self.assertEqual(exercise(new_gate('open-existing'), offline_worker, 1), [429])
        self.assertTrue(offline_worker.close(3))
        self.assertEqual(offline_worker.snapshot()['failed'], 1)
        self.assertTrue(db.is_file())


if __name__ == '__main__': unittest.main(verbosity=2)
