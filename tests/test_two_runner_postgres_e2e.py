#!/usr/bin/env python3
"""Synthetic tests of two-runner fixture validation and output redaction."""
import contextlib
import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import two_runner_postgres_e2e as e2e


class FakeProc:
    def poll(self): return 0


class FakeDB:
    def execute(self, *args): return None
    def commit(self): pass
    def close(self): pass


class RunnerTests(unittest.TestCase):
    def test_bad_contact_or_certificate_does_not_leak(self):
        with tempfile.TemporaryDirectory() as tmp:
            cert = Path(tmp) / 'cert'; cert.write_bytes(b'synthetic certificate')
            contact = Path(tmp) / 'contact'
            contact.write_text(json.dumps({'hostname': 'PRIVATE_MARKER', 'password': 'a' * 48,
                                            'secret': 'b' * 64, 'certificate_sha256': 'c' * 64}))
            out = io.StringIO()
            argv = ['tool', 'peer', '--contact', str(contact), '--cert', str(cert), '--binary', 'fake']
            with patch.object(sys, 'argv', argv), contextlib.redirect_stdout(out):
                self.assertEqual(e2e.main(), 1)
            self.assertNotIn('PRIVATE_MARKER', out.getvalue())
            self.assertNotIn('a' * 48, out.getvalue())
            self.assertIn('No application, throughput or failover pass', out.getvalue())

    def test_relay_provisioning_retries_without_leaking_logs(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(e2e.subprocess, 'Popen', side_effect=[FakeProc(), FakeProc()]) as popen, \
                patch.object(e2e.time, 'sleep'), contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(RuntimeError):
                e2e.start_relay('fake', Path(tmp) / 'relay.log')
            self.assertEqual(popen.call_count, 2)
            diagnostic = json.loads((Path(tmp) / 'relay-diagnostics.json').read_text())
            self.assertEqual(len(diagnostic['attempts']), 2)
            self.assertEqual(diagnostic['attempts'][0]['outcome'], 'process_exited')

    def test_extracts_only_success_banner_url(self):
        log = ('Requesting https://api.trycloudflare.com/tunnel\n'
               'Your quick Tunnel has been created! Visit it at (it may take some time to be reachable):\n'
               '2026 INF | https://synthetic-example.trycloudflare.com |\n')
        self.assertEqual(e2e.quick_tunnel_hostname(log), 'synthetic-example.trycloudflare.com')
        self.assertIsNone(e2e.quick_tunnel_hostname('Requesting https://api.trycloudflare.com/tunnel'))
        self.assertIsNone(e2e.quick_tunnel_hostname('Your quick Tunnel has been created!\nhttps://synthetic-example.trycloudflare.com.bad.example'))

    def test_relay_diagnostic_categories_do_not_retain_log_contents(self):
        for text, expected in [('PRIVATE_MARKER 429 Too Many Requests', 'http_429_observed'),
                               ('PRIVATE_MARKER no such host', 'dns_failure_observed'),
                               ('PRIVATE_MARKER i/o timeout', 'network_timeout_observed'),
                               ('PRIVATE_MARKER unexpected error', 'other_or_unknown')]:
            category = e2e.relay_failure_category(text)
            self.assertEqual(category, expected)
            self.assertNotIn('PRIVATE_MARKER', category)

    def test_client_diagnostics_discard_private_text_and_bound_categories(self):
        collector = e2e.ClientDiagnostics()
        collector.consume(io.StringIO('ERR PRIVATE_MARKER websocket: bad handshake\n'
                                      'ERR PRIVATE_MARKER failed to connect to origin\n'
                                      'INFO PRIVATE_MARKER unrelated\n'
                                      'ERR PRIVATE_MARKER no such host\n'))
        observed = collector.snapshot()
        self.assertEqual(observed, {'websocket_bad_handshake': 1, 'origin_connection_failed': 1, 'unknown_target_dns_failure': 1})
        self.assertNotIn('PRIVATE_MARKER', json.dumps(observed))

    def test_client_dns_failure_classifies_only_lookup_target(self):
        collector = e2e.ClientDiagnostics('secret-test.trycloudflare.com')
        collector.consume(io.StringIO('ERR lookup secret-test.trycloudflare.com on 192.0.2.1:53: no such host\n'
                                      'ERR origin=secret-test.trycloudflare.com lookup other.example on 192.0.2.1:53: no such host\n'
                                      'ERR origin=secret-test.trycloudflare.com no such host\n'))
        observed = collector.snapshot()
        self.assertEqual(observed, {'relay_hostname_dns_failure': 1, 'other_dns_failure': 1, 'unknown_target_dns_failure': 1})
        self.assertNotIn('secret-test', json.dumps(observed))
        self.assertNotIn('192.0.2.1', json.dumps(observed))

    def test_synthetic_assertion_sequence(self):
        with tempfile.TemporaryDirectory() as tmp:
            cert = Path(tmp) / 'cert'; cert.write_bytes(b'synthetic certificate')
            contact = Path(tmp) / 'contact'
            contact.write_text(json.dumps({'hostname': 'synthetic.trycloudflare.com', 'password': 'a' * 48,
                                            'secret': 'b' * 64,
                                            'certificate_sha256': hashlib.sha256(cert.read_bytes()).hexdigest()}))
            class Args: pass
            args = Args(); args.contact = str(contact); args.cert = str(cert); args.binary = 'fake'
            http = [(400, {'reason': 'replay_rejected'}), (200, {'decision': 'allow'}),
                    (200, {'decision': 'allow'}), (429, {'decision': 'rate_limited'})]
            out = io.StringIO()
            with patch.object(e2e, 'start_client', return_value=FakeProc()), patch.object(e2e, 'connection', return_value=FakeDB()), \
                    patch.object(e2e, 'start_service', return_value=(FakeProc(), 12345)), \
                    patch.object(e2e, 'new_box', return_value={'synthetic': 'box'}), \
                    patch.object(e2e, 'query_remote', side_effect=[{'decision': 'allow'}] * 3), \
                    patch.object(e2e, 'http_request', side_effect=http), contextlib.redirect_stdout(out):
                self.assertEqual(e2e.peer(args), 0)
            self.assertIn('not a throughput', out.getvalue())
            self.assertNotIn('synthetic.trycloudflare.com', out.getvalue())
            self.assertNotIn('a' * 48, out.getvalue())


if __name__ == '__main__': unittest.main(verbosity=2)
