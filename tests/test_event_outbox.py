#!/usr/bin/env python3
"""Synthetic optional outbox tests, including actual process-exit boundaries."""
from concurrent.futures import ThreadPoolExecutor
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import multiprocessing
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from wsgiref.simple_server import make_server, WSGIRequestHandler

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'demo'))
from engine import policy
from event_outbox import OutboxFull, OutboxUnavailable, SQLiteEventOutbox
from service import RequestService
from signal_validation import synthetic_signal
from sqlite_engine import SQLiteEngine

EVENT = {'schema': 1, 'decision': 'allow', 'reason': None, 'relation': 'new'}
OTHER = {'schema': 1, 'decision': 'rate_limited', 'reason': None, 'relation': 'inconclusive'}


def exit_at_commit(path, before):
    queue = SQLiteEventOutbox(path, max_pending=4)
    original = queue._connect
    class ExitConnection:
        def __init__(self, connection): self.connection = connection
        def __getattr__(self, name): return getattr(self.connection, name)
        def commit(self):
            if before: os._exit(71)
            self.connection.commit()
            os._exit(72)
    queue._connect = lambda: ExitConnection(original())
    queue.enqueue('a' * 32, EVENT)
    os._exit(73)


def exit_at_ack(path, receipt, before):
    queue = SQLiteEventOutbox(path, max_pending=4)
    original = queue._connect
    class ExitConnection:
        def __init__(self, connection): self.connection = connection
        def __getattr__(self, name): return getattr(self.connection, name)
        def commit(self):
            if before: os._exit(81)
            self.connection.commit()
            os._exit(82)
    queue._connect = lambda: ExitConnection(original())
    queue.ack('a' * 32, receipt)
    os._exit(83)


def enqueue_process(path, number, results):
    try:
        queue = SQLiteEventOutbox(path, max_pending=5)
        queue.enqueue(f'{number:032x}', EVENT)
        results.put('accepted')
    except OutboxFull:
        results.put('full')


class OutboxTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'events.sqlite'

    def create(self, capacity=4):
        return SQLiteEventOutbox(self.path, max_pending=capacity, open_mode='create-new')

    def test_explicit_creation_private_files_and_refusal(self):
        with self.assertRaises(OutboxUnavailable): SQLiteEventOutbox(self.path, max_pending=4)
        self.assertFalse(self.path.exists())
        for suffix in ('-wal', '-shm', '-journal'):
            sidecar = Path(str(self.path) + suffix)
            sidecar.touch()
            with self.assertRaises(OutboxUnavailable): self.create()
            self.assertFalse(self.path.exists())
            sidecar.unlink()
        self.create()
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(OutboxUnavailable): self.create()
        with self.assertRaises(OutboxUnavailable): SQLiteEventOutbox(self.path, max_pending=5)
        for capacity in (0, True, 100001):
            with self.assertRaises(ValueError): SQLiteEventOutbox(self.path, max_pending=capacity)
        self.path.chmod(0o644)
        with self.assertRaises(OutboxUnavailable): SQLiteEventOutbox(self.path, max_pending=4)

    def test_directory_and_symlink_refused(self):
        os.chmod(self.temp.name, 0o755)
        with self.assertRaises(OutboxUnavailable): self.create()
        os.chmod(self.temp.name, 0o700)
        queue = self.create()
        os.chmod(self.temp.name, 0o755)
        try:
            with self.assertRaises(OutboxUnavailable): queue.peek()
        finally:
            os.chmod(self.temp.name, 0o700)
        self.assertEqual(queue.peek(), [])
        alias = self.path.with_name('alias.sqlite')
        alias.symlink_to(self.path.name)
        with self.assertRaises(OutboxUnavailable): SQLiteEventOutbox(alias, max_pending=4)

    def test_validation_privacy_bounded_capacity_and_retry(self):
        queue = self.create(capacity=1)
        for bad in ({**EVENT, 'raw': {'peer_ip': '192.0.2.55'}}, {**EVENT, 'reason': 'secret-marker'},
                    {**EVENT, 'schema': True}, {**EVENT, 'relation': []}, {**EVENT, 'decision': 'other'}, {}):
            with self.subTest(bad=repr(bad)[:50]), self.assertRaises(ValueError): queue.enqueue('1'*32, bad)
        for bad_id in ('', 'A'*32, '0'*33, '0'*31, None):
            with self.assertRaises(ValueError): queue.enqueue(bad_id, EVENT)
        receipt = queue.enqueue('1'*32, EVENT)
        self.assertEqual(queue.enqueue('1'*32, dict(EVENT)), receipt)
        with self.assertRaises(ValueError): queue.enqueue('1'*32, OTHER)
        with self.assertRaises(OutboxFull): queue.enqueue('2'*32, EVENT)
        pending = queue.peek()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0], {'event_id': '1'*32, 'receipt': receipt, 'event': EVENT})
        with sqlite3.connect(self.path) as con: storage = ''.join(con.iterdump())
        for sensitive in ('192.0.2.55', 'secret-marker'):
            self.assertNotIn(sensitive, storage)
        self.assertFalse(queue.ack('1'*32, 'f'*32))
        self.assertTrue(queue.ack('1'*32, receipt))
        self.assertEqual(queue.peek(), [])
        self.assertFalse(queue.ack('1'*32, receipt))
        for limit in (0, True, 101):
            with self.assertRaises(ValueError): queue.peek(limit=limit)

    def test_stale_ack_cannot_remove_a_new_instance(self):
        queue = self.create()
        with patch('event_outbox.secrets.token_hex', side_effect=['1'*32, '2'*32]):
            old = queue.enqueue('a'*32, EVENT)
            self.assertTrue(queue.ack('a'*32, old))
            new = queue.enqueue('a'*32, EVENT)
        self.assertFalse(queue.ack('a'*32, old))
        self.assertEqual(queue.peek()[0]['receipt'], new)
        self.assertTrue(queue.ack('a'*32, new))

    def test_receiver_failure_retry_and_restart(self):
        queue = self.create()
        queue.enqueue('a'*32, EVENT)
        queue.enqueue('b'*32, OTHER)
        first = queue.peek(limit=1)[0]
        # Simulate receiver commit followed by response loss: do not ack locally.
        restarted = SQLiteEventOutbox(self.path, max_pending=4)
        self.assertEqual(restarted.peek(limit=1)[0], first)
        # Real receivers must deduplicate event_id transactionally with their effect.
        self.assertTrue(restarted.ack(first['event_id'], first['receipt']))
        self.assertEqual([row['event_id'] for row in restarted.peek()], ['b'*32])

    def test_process_exit_before_and_after_actual_commit(self):
        self.create()
        ctx = multiprocessing.get_context('spawn')
        for before, expected, exitcode in ((True, [], 71), (False, ['a'*32], 72)):
            process = ctx.Process(target=exit_at_commit, args=(self.path, before))
            process.start(); process.join(20)
            if process.is_alive(): process.terminate(); process.join(10); self.fail('child did not stop')
            self.assertEqual(process.exitcode, exitcode)
            reopened = SQLiteEventOutbox(self.path, max_pending=4)
            self.assertEqual([row['event_id'] for row in reopened.peek()], expected)
        # Caller cannot know whether commit happened; retry with same ID recovers it.
        current = reopened.peek()[0]
        self.assertEqual(reopened.enqueue('a'*32, EVENT), current['receipt'])
        self.assertTrue(reopened.ack(current['event_id'], current['receipt']))

    def test_process_exit_before_and_after_actual_ack_commit(self):
        queue = self.create()
        receipt = queue.enqueue('a'*32, EVENT)
        ctx = multiprocessing.get_context('spawn')
        for before, expected, exitcode in ((True, ['a'*32], 81), (False, [], 82)):
            process = ctx.Process(target=exit_at_ack, args=(self.path, receipt, before))
            process.start(); process.join(20)
            if process.is_alive(): process.terminate(); process.join(10); self.fail('child did not stop')
            self.assertEqual(process.exitcode, exitcode)
            queue = SQLiteEventOutbox(self.path, max_pending=4)
            self.assertEqual([row['event_id'] for row in queue.peek()], expected)
        self.assertFalse(queue.ack('a'*32, receipt))

    def test_multi_process_capacity_and_shared_database(self):
        self.create(capacity=5)
        ctx = multiprocessing.get_context('spawn'); results = ctx.Queue()
        children = [ctx.Process(target=enqueue_process, args=(self.path, n, results)) for n in range(10)]
        for child in children: child.start()
        statuses = [results.get(timeout=30) for _ in children]
        for child in children:
            child.join(30)
            if child.is_alive(): child.terminate(); child.join(10); self.fail('child did not stop')
            self.assertEqual(child.exitcode, 0)
        results.close(); results.join_thread()
        self.assertEqual(statuses.count('accepted'), 5)
        self.assertEqual(statuses.count('full'), 5)
        self.assertEqual(len(SQLiteEventOutbox(self.path, max_pending=5).peek()), 5)

    def test_concurrent_idempotence(self):
        queue = self.create()
        with ThreadPoolExecutor(max_workers=10) as pool:
            receipts = list(pool.map(lambda _: queue.enqueue('a'*32, EVENT), range(20)))
        self.assertEqual(len(set(receipts)), 1)
        self.assertEqual(len(queue.peek()), 1)

    def test_parallel_readers_may_duplicate_delivery_but_only_one_ack_succeeds(self):
        queue = self.create()
        queue.enqueue('a'*32, EVENT)
        with ThreadPoolExecutor(max_workers=8) as pool:
            observed = list(pool.map(lambda _: queue.peek()[0], range(8)))
        self.assertTrue(all(item == observed[0] for item in observed))
        with ThreadPoolExecutor(max_workers=8) as pool:
            acknowledgements = list(pool.map(lambda item: queue.ack(item['event_id'], item['receipt']), observed))
        self.assertEqual(acknowledgements.count(True), 1)
        self.assertEqual(acknowledgements.count(False), 7)
        self.assertEqual(queue.peek(), [])

    def test_invalid_schema_state_and_storage_fail_closed(self):
        queue = self.create()
        queue.enqueue('a'*32, EVENT)
        with sqlite3.connect(self.path) as con:
            con.execute('UPDATE outbox_events SET payload=?', ('{"unexpected":"secret"}',))
        with self.assertRaises(OutboxUnavailable): queue.peek()
        with sqlite3.connect(self.path) as con: con.execute('DROP TABLE outbox_events')
        with self.assertRaises(OutboxUnavailable): queue.enqueue('b'*32, EVENT)
        with self.assertRaises(OutboxUnavailable): SQLiteEventOutbox(self.path, max_pending=4)
        with patch.object(queue, '_connect', side_effect=sqlite3.OperationalError('private-secret-marker')):
            with self.assertRaises(OutboxUnavailable) as error: queue.peek()
            self.assertNotIn('private-secret-marker', str(error.exception))

    def test_readonly_failure_does_not_discard_pending_event(self):
        queue = self.create()
        receipt = queue.enqueue('a'*32, EVENT)
        def readonly():
            return sqlite3.connect(self.path.as_uri() + '?mode=ro', uri=True, isolation_level=None)
        with patch.object(queue, '_connect', side_effect=readonly):
            with self.assertRaises(OutboxUnavailable): queue.ack('a'*32, receipt)
        self.assertEqual(queue.peek()[0]['receipt'], receipt)
        self.assertTrue(queue.ack('a'*32, receipt))

    def test_ambiguous_commit_can_be_retried_with_same_id(self):
        queue = self.create()
        connect = queue._connect
        class AmbiguousConnection:
            def __init__(self, connection): self.connection = connection
            def __getattr__(self, name): return getattr(self.connection, name)
            def commit(self):
                self.connection.commit()
                raise sqlite3.OperationalError('private marker')
        with patch.object(queue, '_connect', side_effect=lambda: AmbiguousConnection(connect())):
            with self.assertRaises(OutboxUnavailable) as error: queue.enqueue('a'*32, EVENT)
            self.assertNotIn('private marker', str(error.exception))
        saved = queue.peek()[0]
        self.assertEqual(queue.enqueue('a'*32, EVENT), saved['receipt'])
        self.assertEqual(len(queue.peek()), 1)

    def test_running_queue_rejects_file_replacement_and_loss(self):
        queue = self.create()
        queue.enqueue('a'*32, EVENT)
        replacement = self.path.with_name('replacement.sqlite')
        SQLiteEventOutbox(replacement, max_pending=4, open_mode='create-new')
        os.replace(replacement, self.path)
        with self.assertRaises(OutboxUnavailable): queue.peek()
        # A fresh instance cannot detect an older valid copy without an anchor.
        self.assertEqual(SQLiteEventOutbox(self.path, max_pending=4).peek(), [])
        self.path.unlink()
        with self.assertRaises(OutboxUnavailable): SQLiteEventOutbox(self.path, max_pending=4)
        self.assertFalse(self.path.exists())

    def test_http_receiver_response_loss_retries_with_transactional_deduplication(self):
        queue = self.create()
        queue.enqueue('a'*32, EVENT)
        receiver_path = Path(self.temp.name) / 'receiver.sqlite'
        with sqlite3.connect(receiver_path) as con:
            con.execute('CREATE TABLE processed (event_id TEXT PRIMARY KEY, payload TEXT NOT NULL)')
        class Receiver(BaseHTTPRequestHandler):
            attempts = 0
            def log_message(self, *args): pass
            def do_POST(self):
                message = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                with sqlite3.connect(receiver_path) as con:
                    con.execute('INSERT OR IGNORE INTO processed VALUES (?,?)',
                                (message['event_id'], json.dumps(message['event'], sort_keys=True)))
                Receiver.attempts += 1
                # Simulate remote commit followed by an unsuccessful response.
                self.send_response(503 if Receiver.attempts == 1 else 200)
                self.send_header('Content-Length', '0')
                self.end_headers()
        server = HTTPServer(('127.0.0.1', 0), Receiver)
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        try:
            for expected in (503, 200):
                item = queue.peek()[0]
                conn = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=5)
                try:
                    conn.request('POST', '/events', json.dumps({'event_id':item['event_id'], 'event':item['event']}),
                                 {'Content-Type':'application/json'})
                    response = conn.getresponse(); response.read()
                    self.assertEqual(response.status, expected)
                finally: conn.close()
                if expected == 200:
                    self.assertTrue(queue.ack(item['event_id'], item['receipt']))
                else:
                    # No local acknowledgement: a restart must retain the event.
                    queue = SQLiteEventOutbox(self.path, max_pending=4)
                    self.assertEqual(queue.peek()[0]['event_id'], item['event_id'])
            self.assertEqual(queue.peek(), [])
            with sqlite3.connect(receiver_path) as con:
                self.assertEqual(con.execute('SELECT count(*) FROM processed').fetchone(), (1,))
            self.assertEqual(Receiver.attempts, 2)
        finally:
            server.shutdown(); server.server_close(); thread.join()

    def test_gate_callback_suppresses_outbox_full_and_can_lose_events(self):
        queue = self.create(capacity=1)
        queue.enqueue('a'*32, EVENT)
        engine = SQLiteEngine(Path(self.temp.name) / 'gate.sqlite', policy(),
                              b'synthetic-persistent-secret-32-bytes', open_mode='create-new')
        gate = RequestService(engine, event_sink=lambda event: queue.enqueue('b'*32, event))
        body = {'signals': {'machine_id': synthetic_signal('machine_id', 'outbox-full')}}
        self.assertEqual(gate.check(body, '192.0.2.1')['decision'], 'allow')
        self.assertEqual([item['event_id'] for item in queue.peek()], ['a'*32])

    def test_http_sqlite_gate_and_pending_delivery_restart(self):
        queue = self.create()
        gate_path = Path(self.temp.name) / 'gate.sqlite'
        settings = policy(override={'max_requests': 1})
        secret = b'synthetic-persistent-secret-32-bytes'
        engine = SQLiteEngine(gate_path, settings, secret, open_mode='create-new')
        pending_id = 'a'*32  # unique synthetic host ID; real hosts generate securely
        def application(environ, start):
            events = []
            gate = RequestService(engine, event_sink=events.append)
            result = gate.check({'signals': {'machine_id': synthetic_signal('machine_id', 'outbox-e2e')}}, environ['REMOTE_ADDR'])
            try:
                queue.enqueue(pending_id, events[0])
                status = '200 OK' if result['decision'] == 'allow' else '429 Too Many Requests'
            except (OutboxUnavailable, OutboxFull, ValueError):
                status = '503 Service Unavailable'
            body = b'synthetic'
            start(status, [('Content-Type', 'text/plain'), ('Content-Length', str(len(body)))])
            return [body]
        class QuietHandler(WSGIRequestHandler):
            def log_message(self, *args): pass
        server = make_server('127.0.0.1', 0, application, handler_class=QuietHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        try:
            con = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=5)
            try:
                con.request('POST', '/protected', body=b'{}')
                response = con.getresponse(); response.read()
                self.assertEqual(response.status, 200)
            finally: con.close()
        finally:
            server.shutdown(); server.server_close(); thread.join()
        # Delivery outage/process restart leaves the accepted event pending.
        queue = SQLiteEventOutbox(self.path, max_pending=4)
        item = queue.peek()[0]
        self.assertEqual(item['event']['decision'], 'allow')
        self.assertTrue(queue.ack(item['event_id'], item['receipt']))
        self.assertEqual(queue.peek(), [])
        engine = SQLiteEngine(gate_path, settings, secret)
        body = {'signals': {'machine_id': synthetic_signal('machine_id', 'outbox-e2e')}}
        self.assertEqual(engine.check(body, '127.0.0.1')['decision'], 'rate_limited')


if __name__ == '__main__': unittest.main(verbosity=2)
