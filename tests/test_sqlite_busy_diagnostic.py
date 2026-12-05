#!/usr/bin/env python3
"""Actual SQLite busy timeout and recovery, using synthetic local data only."""
import sys
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
from sqlite_busy_diagnostic import run


class SQLiteBusyDiagnosticTests(unittest.TestCase):
    def test_real_lock_fails_closed_then_recovers(self):
        result = run()
        self.assertEqual(result['blocked_decision'], 'storage_error')
        self.assertEqual(result['failure_categories'], {'sqlite_busy': 1})
        self.assertEqual(result['recovered_decision'], 'allow')
        self.assertEqual(result['quota_counts_after_recovery'], [1, 1])
        self.assertGreaterEqual(result['blocked_elapsed_seconds'], 0)
        for private in ('192.0.2.1', 'synthetic-busy-test-secret', 'state.sqlite'):
            self.assertNotIn(private, repr(result))


if __name__ == '__main__': unittest.main(verbosity=2)
