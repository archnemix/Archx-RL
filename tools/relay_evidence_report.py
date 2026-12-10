#!/usr/bin/env python3
"""Re-publish allowlisted synthetic relay diagnostics, never raw relay logs."""
import argparse
import json
import os
from pathlib import Path
import re

OUTCOMES = {'hostname_published', 'process_exited', 'hostname_timeout'}
CATEGORIES = {'http_429_observed', 'dns_failure_observed', 'network_timeout_observed',
              'certificate_failure_observed', 'quick_tunnel_request_failed', 'other_or_unknown'}


def validate(raw):
    if not isinstance(raw, dict) or set(raw) != {'schema', 'attempts'} or type(raw['schema']) is not int or raw['schema'] != 1:
        raise ValueError('invalid evidence')
    attempts = raw['attempts']
    if not isinstance(attempts, list) or not 1 <= len(attempts) <= 2:
        raise ValueError('invalid attempts')
    output = []
    for item in attempts:
        if not isinstance(item, dict) or item.get('outcome') not in OUTCOMES:
            raise ValueError('invalid outcome')
        outcome = item['outcome']
        if outcome == 'hostname_published':
            if set(item) != {'outcome'}: raise ValueError('invalid successful attempt')
            output.append({'outcome': outcome})
        else:
            if set(item) != {'outcome', 'category'} or item['category'] not in CATEGORIES:
                raise ValueError('invalid failed attempt')
            output.append({'outcome': outcome, 'category': item['category']})
    return {'schema': 1, 'attempts': output}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--input', required=True)
    parser.add_argument('--source-run', required=True)
    parser.add_argument('--output', required=True)
    args = parser.parse_args()
    try:
        if not re.fullmatch(r'[0-9]{1,20}', args.source_run): raise ValueError('invalid run')
        path = Path(args.input)
        if path.stat().st_size > 4096: raise ValueError('oversized evidence')
        result = validate(json.loads(path.read_text(encoding='utf-8')))
        evidence = {'source_run_id': args.source_run, **result}
        Path(args.output).write_text(json.dumps(evidence, sort_keys=True) + '\n', encoding='utf-8')
        lines = [f"Run {args.source_run}, attempt {i}: {entry['outcome']}, "
                 f"{entry.get('category', 'not_applicable')}."
                 for i, entry in enumerate(result['attempts'], 1)]
        for line in lines:
            print('::notice title=Saved relay evidence::' + line)
        summary = os.environ.get('GITHUB_STEP_SUMMARY')
        if summary:
            with open(summary, 'a', encoding='utf-8') as stream:
                stream.write('\n'.join(lines) + '\n')
        return 0
    except (OSError, ValueError, TypeError, KeyError):
        print('::error title=Saved relay evidence::Unable to validate saved synthetic evidence.')
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
