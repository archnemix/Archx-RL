#!/usr/bin/env python3
"""Synthetic tests for two-runner load accounting; no network or real data."""
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import two_runner_postgres_load as load


def result():
    return {'scheduled': 1820, 'completed': 1820, 'decisions': {'allow': 1820},
            'wall_seconds': 70.0, 'p95_seconds': .04, 'start_offset_seconds': .1,
            'completed_bins': [26] * 70, 'allowed_bins': [26] * 70}


class LoadTests(unittest.TestCase):
    def test_target_and_failures(self):
        a, b = result(), result()
        self.assertEqual(load.evaluate(a, b, 70, 'storage_error', 'allow', 0.5), (52.0, 52.0, True))
        for key, value in (('p95_seconds', 1.0), ('completed', 1819), ('start_offset_seconds', 5.0)):
            changed = result(); changed[key] = value
            self.assertFalse(load.evaluate(a, changed, 70, 'storage_error', 'allow', .5)[2])
        self.assertFalse(load.evaluate(a, b, 70, 'storage_error', 'allow', 30.01)[2])
        self.assertFalse(load.evaluate(a, b, 70, 'allow', 'allow', .5)[2])
        slow = result(); slow.update(scheduled=70, completed=70, decisions={'allow': 70})
        self.assertTrue(load.evaluate(slow, slow, 70, 'storage_error', 'allow', .5, rate=1)[2])

    def test_peak_lowest_average_include_idle_and_exclude_partial_tail(self):
        a = {'wall_seconds': 3.5, 'start_offset_seconds': 0,
             'completed_bins': [0, 2, 1, 4], 'allowed_bins': [0, 1, 1, 2]}
        b = {'wall_seconds': 3.5, 'start_offset_seconds': 0,
             'completed_bins': [0, 0, 0, 5], 'allowed_bins': [0, 0, 0, 1]}
        stats = load.per_second_stats(a, b)
        self.assertEqual(stats['full_seconds'], 3)
        self.assertEqual(stats['completed']['bins'], [0, 2, 1])
        self.assertEqual((stats['completed']['minimum_rps'], stats['completed']['average_rps'], stats['completed']['maximum_rps']), (0, 1.0, 2))
        self.assertEqual(stats['completed']['excluded_partial_tail'], 9)
        self.assertEqual(stats['allowed']['excluded_partial_tail'], 3)

    def test_bounded_result_validation(self):
        cleaned = load.read_json(json.dumps(result()))
        self.assertEqual(cleaned['completed'], 1820)
        self.assertEqual(cleaned['allowed_bins'], [26] * 70)
        bad = result(); bad['decisions'] = {'PRIVATE_MARKER\n::notice::': 1}
        with self.assertRaises(ValueError): load.read_json(json.dumps(bad))
        bad = result(); bad['p95_seconds'] = float('nan')
        with self.assertRaises(ValueError): load.read_json(json.dumps(bad))
        bad = result(); bad['database_wait_samples'] = {'PRIVATE_MARKER': 1}
        with self.assertRaises(ValueError): load.read_json(json.dumps(bad))
        with self.assertRaises(ValueError): load.read_json('x' * 9000)

    def test_connection_failure_categories_do_not_reveal_details(self):
        self.assertEqual(load.connection_failure_category(OSError('PRIVATE_MARKER: connection refused')), 'connection_refused')
        self.assertEqual(load.connection_failure_category(OSError('PRIVATE_MARKER: server certificate verification failed')), 'certificate_verification_failed')
        self.assertEqual(load.connection_failure_category(OSError('PRIVATE_MARKER: unexpected')), 'other_or_unknown')

    def test_transient_tunnel_connectivity_retries_without_exposing_errors(self):
        with patch.object(load.time, 'sleep'):
            with patch.object(load.time, 'monotonic', side_effect=[0, 1, 2]), \
                    patch('builtins.print') as output:
                attempts = unittest.mock.Mock(side_effect=[OSError('PRIVATE_MARKER'), OSError('PRIVATE_MARKER'), 'ready'])
                self.assertEqual(load.connect_with_retry(attempts, timeout=30), 'ready')
                output.assert_not_called()

    def test_exhausted_connection_reports_only_allowlisted_category(self):
        output = unittest.mock.Mock()
        with patch.object(load.time, 'monotonic', side_effect=[0, 31]), patch.object(load, 'note', output):
            with self.assertRaises(RuntimeError):
                load.connect_with_retry(unittest.mock.Mock(side_effect=OSError('PRIVATE_MARKER connection refused')), timeout=30)
        text = str(output.call_args)
        self.assertIn('connection_refused=1', text)
        self.assertNotIn('PRIVATE_MARKER', text)

    def test_fractional_rate_is_accepted_and_validation_uses_offered_bound(self):
        # A fractional rate (the 0.5/s gate) must validate; the bound is on
        # the offered workload, not on a minimum integer rate.
        for rate in (0.5, 2.5, 1000):
            with self.subTest(rate=rate), patch.object(load, 'source') as fake_source:
                fake_source.return_value = 0
                with patch.object(sys, 'argv', ['two_runner_postgres_load.py', 'source',
                                                '--seconds', '70', '--rate-per-node', str(rate),
                                                '--directory', 'unused', '--cert', 'unused', '--binary', 'unused']):
                    self.assertEqual(load.main(), 0)
                    self.assertEqual(fake_source.call_count, 1)
                    self.assertEqual(fake_source.call_args[0][0].rate_per_node, rate)
        for bad in ('0', '1001'):
            with self.subTest(bad_rate=bad), patch.object(load, 'source') as fake_source:
                with patch.object(sys, 'argv', ['two_runner_postgres_load.py', 'source',
                                                '--seconds', '70', '--rate-per-node', bad,
                                                '--directory', 'unused', '--cert', 'unused', '--binary', 'unused']), \
                        patch.object(load, 'note'):
                    load.main()
                    self.assertEqual(fake_source.call_count, 0)

    def test_small_synthetic_scheduled_workload(self):
        with patch.object(load, 'call', return_value='allow'):
            observed = load.drive(1234, 1, 0, 0.0)
        self.assertEqual(observed['scheduled'], 26)
        self.assertEqual(observed['completed'], 26)
        self.assertEqual(observed['decisions'], {'allow': 26})
        self.assertGreaterEqual(observed['wall_seconds'], 1.0)
        self.assertEqual(sum(observed['completed_bins']), 26)
        self.assertEqual(sum(observed['allowed_bins']), 26)


if __name__ == '__main__': unittest.main(verbosity=2)
