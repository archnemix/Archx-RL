#!/usr/bin/env python3
"""Write allowlisted per-job status for synthetic load attempts, not raw logs."""
import argparse
import json
import os
from pathlib import Path
import re

from postgres_soak_report import hardware, sanitize_hardware

STEPS = ('checkout', 'python', 'dependencies', 'database', 'key', 'rendezvous',
         'startup', 'contact', 'workload', 'verify')
OUTCOMES = {'success', 'failure', 'cancelled', 'skipped'}


def build_record(role, env, host):
    if role not in ('first', 'second'):
        raise ValueError('invalid runner role')
    sha = env.get('GITHUB_SHA', '')
    run = env.get('GITHUB_RUN_ID', '')
    attempt = env.get('GITHUB_RUN_ATTEMPT', '')
    outcome = env.get('JOB_OUTCOME', '')
    return {'schema': 1, 'runner_role': role,
            'tested_commit': sha if re.fullmatch(r'[0-9a-f]{40}', sha) else None,
            'github_run_id': run if re.fullmatch(r'[0-9]{1,20}', run) else None,
            'attempt': int(attempt) if re.fullmatch(r'[0-9]{1,6}', attempt) else None,
            'job_outcome_before_evidence': outcome if outcome in OUTCOMES else 'unknown',
            'steps': {step: (env.get('STEP_' + step.upper())
                             if env.get('STEP_' + step.upper()) in OUTCOMES else 'not_run')
                      for step in STEPS},
            'runner': sanitize_hardware(host),
            'limitations': ['Step outcomes only; no pass is inferred for skipped or unrun work.',
                            'Detailed workload evidence is stored separately when available.']}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--role', choices=('first', 'second'), required=True)
    parser.add_argument('--output', required=True)
    args = parser.parse_args()
    try:
        host = hardware()
    except Exception:
        host = {}
    data = build_record(args.role, os.environ, host)
    Path(args.output).write_text(json.dumps(data, indent=2, sort_keys=True) + '\n', encoding='utf-8')


if __name__ == '__main__':
    main()
