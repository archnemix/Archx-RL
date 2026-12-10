#!/usr/bin/env python3
"""Evidence must report attempts without including untrusted raw diagnostics."""
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import two_runner_attempt_evidence as attempt
import two_runner_postgres_load as load


class AttemptEvidenceTests(unittest.TestCase):
    def test_job_status_allowlist(self):
        result = attempt.build_record('first', {
            'GITHUB_SHA': 'a' * 40, 'GITHUB_RUN_ID': '42', 'GITHUB_RUN_ATTEMPT': '2',
            'JOB_OUTCOME': 'failure', 'STEP_CHECKOUT': 'success',
            'STEP_STARTUP': 'failure', 'STEP_WORKLOAD': 'PRIVATE_MARKER\nsecret'}, {})
        self.assertEqual(result['steps']['startup'], 'failure')
        self.assertEqual(result['steps']['workload'], 'not_run')
        self.assertEqual(result['job_outcome_before_evidence'], 'failure')
        self.assertNotIn('PRIVATE_MARKER', json.dumps(result))
        self.assertEqual(result['tested_commit'], 'a' * 40)

    def test_incomplete_run_preserves_measurement_not_existing_file(self):
        with tempfile.TemporaryDirectory() as root:
            output = Path(root) / 'evidence.json'
            output.write_text('{"private":"PRIVATE_MARKER"}')
            with patch.object(load, 'LAST_MEASUREMENT', {'first_runner': {'completed': 7}}), \
                    patch.object(load, 'CONNECTION_FAILURES', {'connection_closed': 2, 'PRIVATE_MARKER': 4}):
                load.record_incomplete_peer(output, 'verified TLS database connection')
            data = json.loads(output.read_text())
            self.assertEqual(data['first_runner']['completed'], 7)
            self.assertEqual(data['connection_failure_counts'], {'connection_closed': 2})
            self.assertIsNone(data['workload_and_recovery_passed'])
            self.assertNotIn('PRIVATE_MARKER', json.dumps(data))
            with patch.object(load, 'LAST_MEASUREMENT', None):
                load.record_incomplete_peer(output, 'unsafe unknown stage')
            data = json.loads(output.read_text())
            self.assertEqual(data['failure_stage'], 'unknown')
            self.assertNotIn('first_runner', data)
            with patch.object(load, 'LAST_MEASUREMENT', {'workload_and_recovery_passed': True}):
                load.record_incomplete_peer(output, 'peer result notification')
            self.assertTrue(json.loads(output.read_text())['workload_and_recovery_passed'])
            collector = load.fixture.ClientDiagnostics()
            collector.consume(io.StringIO('ERR PRIVATE_MARKER websocket: bad handshake\n'))
            with patch.object(load, 'CLIENT_DIAGNOSTICS', collector), patch.object(load, 'note'):
                load.record_incomplete_peer(output, 'verified TLS database connection')
            saved = output.read_text()
            self.assertEqual(json.loads(saved)['client_relay_error_categories'], {'websocket_bad_handshake': 1})
            self.assertNotIn('PRIVATE_MARKER', saved)


if __name__ == '__main__':
    unittest.main(verbosity=2)
