#!/usr/bin/env python3
"""Synthetic tests of the two-runner prerequisite's bounded redaction."""
import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import two_runner_network_probe as probe


class FakeSocket:
    def __enter__(self): return self
    def __exit__(self, *args): return False
    def settimeout(self, _): pass
    def sendall(self, _): pass
    def recv(self, _): return b'authenticated synthetic probe ok'


class ProbeTests(unittest.TestCase):
    def test_authenticated_probe_does_not_print_contact(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'contact'
            token = 'a' * 48
            path.write_text(json.dumps({'addresses': ['192.168.1.17'], 'port': 45678, 'token': token}))
            out = io.StringIO()
            with patch.object(probe.socket, 'create_connection', return_value=FakeSocket()), contextlib.redirect_stdout(out):
                self.assertEqual(probe.probe(path), 0)
            self.assertNotIn(token, out.getvalue())
            self.assertNotIn('192.168.1.17', out.getvalue())
            self.assertIn('not an application or failover test', out.getvalue())

    def test_unreachable_and_invalid_fail_without_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'contact'
            path.write_text(json.dumps({'addresses': ['192.168.1.17'], 'port': 45678, 'token': 'a' * 48}))
            out = io.StringIO()
            with patch.object(probe.socket, 'create_connection', side_effect=OSError('private-marker')), contextlib.redirect_stdout(out):
                self.assertEqual(probe.probe(path), 1)
            self.assertIn('no multi-server end-to-end test ran', out.getvalue())
            self.assertNotIn('private-marker', out.getvalue())
            path.write_text(json.dumps({'addresses': ['127.0.0.1'], 'port': 45678, 'token': 'a' * 48}))
            with contextlib.redirect_stdout(out): self.assertEqual(probe.probe(path), 1)

    def test_listener_timeout_is_not_a_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = Path(tmp) / 'result'
            result.write_text('timeout')
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(probe.await_result(result, 1), 1)


if __name__ == '__main__': unittest.main(verbosity=2)
