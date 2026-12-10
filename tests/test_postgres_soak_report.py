#!/usr/bin/env python3
"""Synthetic reporting validation; no database or GitHub required."""
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import postgres_soak_report as report


def example():
    return {'requested_seconds': 7200, 'offered_rps': 52, 'scheduled': 374400,
            'completed': 374400, 'wall_seconds': 7200.1, 'completed_per_second': 51.999,
            'p95_seconds_including_queue': 0.04, 'decisions': {'allow': 374400},
            'simulated_connection_outage': 'storage_error', 'after_outage': 'allow',
            'recovery_seconds': 0.12, 'actual_guard_lock_timeout': 'storage_error',
            'after_lock_release': 'allow', 'lock_recovery_seconds': 0.15}


class EvidenceTests(unittest.TestCase):
    def test_target_and_limited_claims(self):
        result = report.sanitize_result(example())
        self.assertTrue(result['selected_target_met'])
        output = io.StringIO()
        with patch.dict(os.environ, {}, clear=True), contextlib.redirect_stdout(output):
            report.publish(result, None)
        self.assertIn('not maximum capacity', output.getvalue())
        self.assertIn('one host', output.getvalue())
        self.assertIn('not recorded', output.getvalue())
        low = example(); low.update(offered_rps=1, scheduled=7200, completed=7200,
                                    completed_per_second=.999, decisions={'allow': 7200})
        self.assertTrue(report.sanitize_result(low)['selected_target_met'])
        for key, value in (('p95_seconds_including_queue', 1), ('completed', 374399),
                           ('recovery_seconds', 31), ('requested_seconds', 60)):
            raw = example(); raw[key] = value
            self.assertFalse(report.sanitize_result(raw)['selected_target_met'])

    def test_per_second_bins_include_idle_and_drop_partial_tail(self):
        raw = example()
        raw.update(requested_seconds=3, offered_rps=2, scheduled=6, completed=6,
                   wall_seconds=3.5, completed_per_second=1.714,
                   decisions={'allow': 4, 'storage_error': 2},
                   completed_bins=[0, 2, 1, 3], allowed_bins=[0, 1, 1, 2])
        result = report.sanitize_result(raw)
        samples = result['one_second_samples']
        self.assertEqual(samples['completed']['bins'], [0, 2, 1])
        self.assertEqual((samples['completed']['minimum_rps'], samples['completed']['average_rps'], samples['completed']['maximum_rps']), (0, 1.0, 2))
        self.assertEqual(samples['completed']['excluded_partial_tail'], 3)
        self.assertEqual(samples['allowed']['excluded_partial_tail'], 2)
        raw['allowed_bins'][1] = 99
        with self.assertRaises(ValueError): report.sanitize_result(raw)

    def test_invalid_and_untrusted_data_not_copied(self):
        raw = example(); raw['extra'] = 'PRIVATE_MARKER'
        raw['decisions']['untrusted\n::notice::PRIVATE_MARKER'] = 1
        with self.assertRaises(ValueError): report.sanitize_result(raw)
        raw = example(); raw['p95_seconds_including_queue'] = float('nan')
        with self.assertRaises(ValueError): report.sanitize_result(raw)
        self.assertEqual(report.clean_string('CPU\n::notice::PRIVATE_MARKER'), 'unavailable')
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'result.json'
            path.write_text(json.dumps({'private': 'PRIVATE_MARKER'}), encoding='utf-8')
            output = io.StringIO()
            with patch.object(sys, 'argv', ['report', '--result', str(path), '--output', str(path) + '.out']), contextlib.redirect_stdout(output):
                self.assertEqual(report.main(), 1)
            self.assertNotIn('PRIVATE_MARKER', output.getvalue())

    def test_hardware_is_allowlisted(self):
        data = report.sanitize_hardware({'cpu_model': 'Example CPU @ 2.00GHz', 'serial': 'PRIVATE_MARKER',
                                         'logical_cpus': 4, 'memory_kib': 16384})
        self.assertNotIn('serial', data)
        self.assertEqual(data['cpu_model'], 'Example CPU @ 2.00GHz')
        self.assertEqual(data['logical_cpus'], 4)
        self.assertIsNone(data['affinity_cpus'])


if __name__ == '__main__': unittest.main(verbosity=2)
