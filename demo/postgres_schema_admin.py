#!/usr/bin/env python3
"""Offline experimental PostgreSQL schema transition, not safe failover/restore."""
import argparse
import os
from pathlib import Path
import sys

from engine import policy
from service import parse_json


def main(argv=None):
    parser = argparse.ArgumentParser(description='Experimental PostgreSQL schema change; stop and drain ALL writers')
    parser.add_argument('--confirm-offline', action='store_true')
    parser.add_argument('--preset', choices=('basic', 'standard', 'hard'), default='basic')
    parser.add_argument('--config', required=True, help='current JSON policy override')
    parser.add_argument('--source', type=int, choices=(1, 2), required=True)
    parser.add_argument('--target', type=int, choices=(1, 2), required=True)
    args = parser.parse_args(argv)
    if not args.confirm_offline:
        parser.error('all writers must be stopped and drained; explicitly confirm offline maintenance')
    if args.source == args.target:
        parser.error('source and target schema must differ')
    secret = os.environ.get('ARCHX_DEMO_SECRET', '').encode()
    dsn = os.environ.get('ARCHX_POSTGRES_DSN')
    if len(secret) < 32 or not dsn:
        parser.error('ARCHX_DEMO_SECRET and ARCHX_POSTGRES_DSN are required')
    try:
        import psycopg
        from postgres_engine import PostgresEngine, switch_schema
        settings = policy(args.preset, parse_json(Path(args.config).read_bytes()))
        def connect(): return psycopg.connect(dsn, connect_timeout=3)
        engine = PostgresEngine(connect, settings, secret, schema_version=args.source)
        switch_schema(engine, args.target)
    except Exception:
        # A commit can have succeeded even if its response was lost. Do not
        # emit the DSN, path, exception or secret, or automatically retry.
        print('Maintenance failed or outcome is ambiguous; keep all writers stopped and inspect state before any retry.', file=sys.stderr)
        return 1
    print('Offline schema update completed; verify the selected schema before starting writers.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
