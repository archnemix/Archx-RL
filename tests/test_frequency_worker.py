#!/usr/bin/env python3
"""Synthetic bounded-worker tests; no network or real identities."""
import sys
import threading
import time
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'demo'))
from frequency_worker import FrequencyWorker
from redis_frequency import RedisFrequencyIndex


class FakeIndex:
    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()
        self.calls = []
        self.fail = False
        self.deriver = RedisFrequencyIndex(self, secret=b'synthetic-worker-secret-32-bytes!', namespace='worker', threshold=2)
    def eval(self, *args): raise AssertionError('Unexpected network call')
    def token(self, identity): return self.deriver.token(identity)
    def record_token(self, token):
        self.calls.append(token)
        self.entered.set()
        if not self.release.wait(5): raise RuntimeError('synthetic timeout')
        if self.fail: raise RuntimeError('synthetic sensitive error')


class FrequencyWorkerTests(unittest.TestCase):
    def test_configuration_and_lifecycle(self):
        index = FakeIndex()
        for capacity in (0, 100001, True, '1'):
            with self.subTest(capacity=capacity), self.assertRaises(ValueError): FrequencyWorker(index, max_pending=capacity)
        with self.assertRaises(ValueError): FrequencyWorker(object(), max_pending=1)
        worker = FrequencyWorker(index, max_pending=1)
        self.assertFalse(worker.offer('synthetic-user'))
        worker.start()
        with self.assertRaises(RuntimeError): worker.start()
        for timeout in (-1, float('inf'), float('nan'), True, 601, 10**1000):
            with self.subTest(timeout=type(timeout).__name__), self.assertRaises(ValueError): worker.close(timeout)
        self.assertTrue(worker.close(2))
        self.assertFalse(worker.offer('synthetic-user'))
        with self.assertRaises(RuntimeError): worker.start()
        self.assertEqual(worker.snapshot()['dropped'], 2)

    def test_bounded_queue_no_raw_identity_and_stalled_shutdown(self):
        index = FakeIndex()
        worker = FrequencyWorker(index, max_pending=1)
        worker.start()
        self.assertTrue(worker.offer('synthetic-user-1'))
        self.assertTrue(index.entered.wait(2))
        self.assertTrue(worker.offer('synthetic-user-2'))
        self.assertFalse(worker.offer('synthetic-user-3'))
        self.assertNotIn('synthetic-user', repr(list(worker._queue.queue)))
        self.assertFalse(worker.close(0.01))
        self.assertFalse(worker.offer('synthetic-user-4'))
        index.release.set()
        self.assertTrue(worker.close(3))
        self.assertEqual(index.calls, [index.token('synthetic-user-1'), index.token('synthetic-user-2')])
        self.assertEqual(worker.snapshot(), {'accepted': 2, 'dropped': 2, 'delivered': 2, 'failed': 0})

    def test_failure_is_not_retried_or_logged(self):
        index = FakeIndex()
        index.fail = True
        index.release.set()
        worker = FrequencyWorker(index, max_pending=10)
        worker.start()
        self.assertTrue(worker.offer('synthetic-user'))
        self.assertTrue(worker.close(3))
        self.assertEqual(worker.snapshot(), {'accepted': 1, 'dropped': 0, 'delivered': 0, 'failed': 1})
        self.assertEqual(index.calls, [index.token('synthetic-user')])
        self.assertNotIn('synthetic', repr(worker.snapshot()))

    def test_many_producers_and_close(self):
        index = FakeIndex()
        index.release.set()
        worker = FrequencyWorker(index, max_pending=200)
        worker.start()
        threads = [threading.Thread(target=lambda n=n: [worker.offer('synthetic-' + str(n)) for _ in range(20)])
                   for n in range(5)]
        for thread in threads: thread.start()
        for thread in threads: thread.join(3)
        self.assertTrue(worker.close(3))
        stats = worker.snapshot()
        self.assertEqual(stats['accepted'] + stats['dropped'], 100)
        self.assertEqual(stats['delivered'], stats['accepted'])
        self.assertEqual(stats['failed'], 0)


if __name__ == '__main__': unittest.main(verbosity=2)
