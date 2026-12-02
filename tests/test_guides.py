"""Check the component guide map and local Markdown references.

These checks detect broken references and key boundary disclaimers; they do
not establish that all documentation is complete or a deployment is safe.
"""
import re
import unittest
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[1]
GUIDES = ('Native-Core.md', 'Policy-Service.md', 'Browser-Protocol.md',
          'Privacy-Security.md', 'Deployment.md')


def anchors(text):
    found = set()
    for heading in re.findall(r'^#{1,6}\s+(.+?)\s*$', text, flags=re.MULTILINE):
        heading = re.sub(r'[^\w\- ]', '', heading.lower()).replace(' ', '-')
        found.add(heading)
    return found


def pr_ci_guardrail_violations(text):
    """Check selected literal CI conventions, not arbitrary YAML or security.

    This conservative smoke check intentionally requires the current simple
    workflow layout. GitHub's effective rules and fork permissions still need
    independent configuration and verification.
    """
    active = '\n'.join(line for line in text.splitlines() if not line.lstrip().startswith('#'))
    failures = []
    if not re.search(r'^on:\s*\n  push:\s*\n  pull_request:\s*\n', active, re.MULTILINE):
        failures.append('unfiltered push and pull_request events')
    if re.search(r'^\s*pull_request_target\s*:', active, re.MULTILINE):
        failures.append('privileged pull_request_target event')
    declarations = re.findall(r'^\s*permissions\s*:', active, re.MULTILINE)
    if len(declarations) != 1 or not re.search(r'^permissions:\s*\n  contents: read\s*\n', active, re.MULTILINE):
        failures.append('read-only workflow permissions')
    if re.search(r'\$\{\{\s*(?:secrets|github\.token)\b', active, re.IGNORECASE):
        failures.append('secret or explicit token reference')
    if not re.search(r'^    name: Linux full regression\s*$', active, re.MULTILINE):
        failures.append('stable required job name')
    if not re.search(r'- uses: actions/checkout@[0-9a-f]{40}[^\n]*\n'
                     r'        with:\s*\n          persist-credentials: false\s*\n', active):
        failures.append('pinned checkout without persisted credentials')
    return failures


class GuideTests(unittest.TestCase):
    def test_temporary_merge_block_verification(self):
        self.fail('Temporary synthetic failure to verify required status; remove before merging')

    def test_guide_map_and_local_references(self):
        readme = (ROOT / 'README.md').read_text(encoding='utf-8')
        for name in GUIDES:
            path = ROOT / 'Docs' / 'Guides' / name
            with self.subTest(guide=name):
                self.assertIn('Docs/Guides/' + name, readme)
                content = path.read_text(encoding='utf-8')
                for target in re.findall(r'\]\(([^)]+)\)', content):
                    if '://' in target or target.startswith('mailto:'):
                        continue
                    filename, _, fragment = target.partition('#')
                    destination = (path.parent / unquote(filename)).resolve() if filename else path
                    self.assertTrue(destination.is_file(), target)
                    if fragment:
                        self.assertIn(fragment, anchors(destination.read_text(encoding='utf-8')), target)

    def test_linux_pr_ci_conventions_and_guardrail_mutations(self):
        workflow = (ROOT / '.github' / 'workflows' / 'ci.yml').read_text(encoding='utf-8')
        self.assertEqual(pr_ci_guardrail_violations(workflow), [])
        mutations = (
            ('  pull_request:\n', '  pull_request_target:\n', 'unfiltered push and pull_request events'),
            ('  contents: read\n', '  contents: write\n', 'read-only workflow permissions'),
            ('          persist-credentials: false\n', '          persist-credentials: true\n',
             'pinned checkout without persisted credentials'),
            ('    name: Linux full regression\n', '    name: Changed job\n', 'stable required job name'),
        )
        for old, new, expected in mutations:
            with self.subTest(expected=expected):
                self.assertIn(old, workflow)
                self.assertIn(expected, pr_ci_guardrail_violations(workflow.replace(old, new, 1)))
        self.assertIn('secret or explicit token reference',
                      pr_ci_guardrail_violations(workflow + '\n  run: ${{ secrets.PRIVATE_VALUE }}\n'))
        self.assertIn('read-only workflow permissions',
                      pr_ci_guardrail_violations(workflow + '\n    permissions: write-all\n'))

    def test_key_component_boundaries_are_explicit(self):
        def content(name):
            return (ROOT / 'Docs' / 'Guides' / name).read_text(encoding='utf-8').lower()
        self.assertIn('separate from the python request-policy engine', content('Native-Core.md'))
        self.assertIn('not** the c token-bucket api', content('Policy-Service.md'))
        self.assertIn('cannot read linux machine ids', content('Browser-Protocol.md'))
        self.assertIn('not authentication', content('Privacy-Security.md'))
        self.assertIn('no supported production deployment profile', content('Deployment.md'))


if __name__ == '__main__':
    unittest.main(verbosity=2)
