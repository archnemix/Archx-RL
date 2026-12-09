#!/usr/bin/env python3
"""Reject untrusted extra data when republishing synthetic relay results."""
import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import relay_evidence_report as report


class ReportTests(unittest.TestCase):
    def test_allowlisted_results(self):
        evidence = {'schema': 1, 'attempts': [{'outcome': 'process_exited', 'category': 'other_or_unknown'},
                                             {'outcome': 'hostname_published'}]}
        self.assertEqual(report.validate(evidence), evidence)

    def test_untrusted_details_and_categories_are_not_printed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'evidence.json'
            path.write_text(json.dumps({'schema': 1, 'attempts': [{'outcome': 'process_exited',
                              'category': 'PRIVATE_MARKER', 'detail': 'PRIVATE_MARKER'}]}))
            output = io.StringIO()
            args = ['report', '--input', str(path), '--source-run', '123', '--output', str(Path(tmp) / 'out')]
            with patch.object(sys, 'argv', args), contextlib.redirect_stdout(output):
                self.assertEqual(report.main(), 1)
            self.assertNotIn('PRIVATE_MARKER', output.getvalue())
            self.assertFalse((Path(tmp) / 'out').exists())

    def test_invalid_shapes_rejected(self):
        for evidence in ({'schema': True, 'attempts': []},
                         {'schema': 1, 'attempts': [{'outcome': 'hostname_published', 'category': 'other_or_unknown'}]},
                         {'schema': 1, 'attempts': [{'outcome': 'hostname_timeout'}]},
                         {'schema': 1, 'attempts': [{'outcome': 'hostname_published'}] * 3},
                         {'schema': 1, 'attempts': [{'outcome': 'hostname_published'}], 'extra': 'PRIVATE_MARKER'}):
            with self.subTest(evidence=evidence), self.assertRaises(ValueError):
                report.validate(evidence)


if __name__ == '__main__':
    unittest.main(verbosity=2)
