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
            'wall_seconds': 70.0, 'p95_seconds': .04, 'start_offset_seconds': .1}


class LoadTests(unittest.TestCase):
    def test_target_and_failures(self):
        a, b = result(), result()
        self.assertEqual(load.evaluate(a, b, 70, 'storage_error', 'allow', 0.5), (52.0, 52.0, True))
        for key, value in (('p95_seconds', 1.0), ('completed', 1819), ('start_offset_seconds', 5.0)):
            changed = result(); changed[key] = value
            self.assertFalse(load.evaluate(a, changed, 70, 'storage_error', 'allow', .5)[2])
        self.assertFalse(load.evaluate(a, b, 70, 'storage_error', 'allow', 30.01)[2])
        self.assertFalse(load.evaluate(a, b, 70, 'allow', 'allow', .5)[2])

    def test_bounded_result_validation(self):
        self.assertEqual(load.read_json(json.dumps(result())), result())
        bad = result(); bad['decisions'] = {'PRIVATE_MARKER\n::notice::': 1}
        with self.assertRaises(ValueError): load.read_json(json.dumps(bad))
        bad = result(); bad['p95_seconds'] = float('nan')
        with self.assertRaises(ValueError): load.read_json(json.dumps(bad))
        with self.assertRaises(ValueError): load.read_json('x' * 9000)

    def test_transient_tunnel_connectivity_retries_without_exposing_errors(self):
        with patch.object(load.time, 'sleep'):
            with patch.object(load.time, 'monotonic', side_effect=[0, 1, 2]), \
                    patch('builtins.print') as output:
                attempts = unittest.mock.Mock(side_effect=[OSError('PRIVATE_MARKER'), OSError('PRIVATE_MARKER'), 'ready'])
                self.assertEqual(load.connect_with_retry(attempts, timeout=30), 'ready')
                output.assert_not_called()

    def test_small_synthetic_scheduled_workload(self):
        with patch.object(load, 'call', return_value='allow'):
            observed = load.drive(1234, 1, 0, 0.0)
        self.assertEqual(observed['scheduled'], 26)
        self.assertEqual(observed['completed'], 26)
        self.assertEqual(observed['decisions'], {'allow': 26})
        self.assertGreaterEqual(observed['wall_seconds'], 1.0)


if __name__ == '__main__': unittest.main(verbosity=2)
