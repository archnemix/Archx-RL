#!/usr/bin/env python3
"""Redaction and failure behavior of synthetic aggregate wait sampling."""
import json
from pathlib import Path
import sys
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import postgres_wait_sampler as sampler


class WaitTests(unittest.TestCase):
    def test_fixed_categories_only(self):
        result = sampler.summarize([('active', 'Lock', 3), ('active', None, 2),
                                    ('idle', 'Client', 4), ('PRIVATE_MARKER', 'PRIVATE_MARKER', 1)])
        self.assertEqual(result['active_lock'], 3)
        self.assertEqual(result['active_without_wait'], 2)
        self.assertEqual(result['idle'], 4)
        self.assertEqual(result['other_state'], 1)
        self.assertNotIn('PRIVATE_MARKER', json.dumps(result))
        with self.assertRaises(ValueError): sampler.summarize([('active', 'Lock', -1)])

    def test_worker_reports_sample_failures_without_messages(self):
        def unavailable(): raise RuntimeError('PRIVATE_MARKER')
        probe = sampler.WaitSampler(unavailable, interval=.01)
        probe.start(); time.sleep(.05); probe.stop()
        observed = sampler.validate(probe.snapshot())
        self.assertTrue(observed['collector_stopped'])
        self.assertGreater(observed['failures'], 0)
        self.assertNotIn('PRIVATE_MARKER', json.dumps(observed))

    def test_validate_rejects_untrusted_and_inconsistent(self):
        probe = sampler.WaitSampler(lambda: None)
        observed = probe.snapshot()
        observed['sums']['PRIVATE_MARKER'] = 1
        with self.assertRaises(ValueError): sampler.validate(observed)
        observed = probe.snapshot()
        observed['peaks']['active_lock'] = 1
        with self.assertRaises(ValueError): sampler.validate(observed)


if __name__ == '__main__': unittest.main(verbosity=2)
