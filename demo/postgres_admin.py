#!/usr/bin/env python3
"""Experimental offline PostgreSQL threshold changes; not production recovery."""
import argparse
import os
from pathlib import Path
import sys

from engine import policy
from service import parse_json


def main(argv=None):
    parser = argparse.ArgumentParser(description='Experimental PostgreSQL policy maintenance; stop and drain ALL writers')
    parser.add_argument('--confirm-offline', action='store_true')
    parser.add_argument('--preset', choices=('basic', 'standard', 'hard'), default='basic')
    parser.add_argument('--config', required=True, help='current JSON policy override')
    parser.add_argument('--target-config', required=True, help='target JSON policy override')
    parser.add_argument('--schema-version', type=int, choices=(1, 2), default=1)
    parser.add_argument('--allow-weakening', action='store_true')
    args = parser.parse_args(argv)
    if not args.confirm_offline:
        parser.error('all writers must be stopped and drained; explicitly confirm offline maintenance')
    secret = os.environ.get('ARCHX_DEMO_SECRET', '').encode()
    dsn = os.environ.get('ARCHX_POSTGRES_DSN')
    if len(secret) < 32 or not dsn:
        parser.error('ARCHX_DEMO_SECRET and ARCHX_POSTGRES_DSN are required')
    try:
        import psycopg
        from postgres_engine import PostgresEngine, switch_policy
        current = policy(args.preset, parse_json(Path(args.config).read_bytes()))
        target = policy(args.preset, parse_json(Path(args.target_config).read_bytes()))
        def connect(): return psycopg.connect(dsn, connect_timeout=3)
        engine = PostgresEngine(connect, current, secret, schema_version=args.schema_version)
        switch_policy(engine, target, allow_weakening=args.allow_weakening)
    except Exception:
        # A commit may already have succeeded. Do not leak DSNs, file paths,
        # error text or secrets; keep all writers stopped and inspect offline.
        print('Maintenance failed or outcome is ambiguous; keep all writers stopped and inspect state before any retry.', file=sys.stderr)
        return 1
    print('Offline policy update completed; verify the selected policy before starting writers.')
    return 0


if __name__ == '__main__': sys.exit(main())
