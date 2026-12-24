#!/usr/bin/env python3
"""Experimental fenced PostgreSQL backup and restore; not disaster recovery.

All writers must be stopped and drained before the backup and kept stopped
through the restore and verification. Never log or publish DSNs, paths,
secrets, backup contents or raw errors.
"""
import argparse
import os
from pathlib import Path
import sys

from engine import policy
from service import parse_json


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='Experimental PostgreSQL backup/restore; stop and drain ALL writers first')
    parser.add_argument('--confirm-offline', action='store_true',
                        help='confirm all writers are stopped and drained and stay stopped')
    parser.add_argument('--preset', choices=('basic', 'standard', 'hard'), default='basic')
    parser.add_argument('--config', required=True, help='current JSON policy override')
    parser.add_argument('--schema-version', type=int, choices=(1, 2), default=1)
    parser.add_argument('--backup', required=True, help='backup file path')
    parser.add_argument('--manifest', required=True, help='authentication manifest path')
    sub = parser.add_subparsers(dest='action', required=True)
    sub.add_parser('backup', help='snapshot the fenced store to an authenticated file')
    sub.add_parser('restore', help='restore into the same primary after freshness checks')
    args = parser.parse_args(argv)
    if not args.confirm_offline:
        parser.error('all writers must be stopped and drained; explicitly confirm offline maintenance')
    secret = os.environ.get('ARCHX_DEMO_SECRET', '').encode()
    dsn = os.environ.get('ARCHX_POSTGRES_DSN')
    if len(secret) < 32 or not dsn:
        parser.error('ARCHX_DEMO_SECRET and ARCHX_POSTGRES_DSN are required')
    try:
        import psycopg
        from postgres_backup import create_backup, restore_backup
        from postgres_engine import PostgresEngine
        settings = policy(args.preset, parse_json(Path(args.config).read_bytes()))
        def connect(): return psycopg.connect(dsn, connect_timeout=3)
        if args.action == 'backup':
            engine = PostgresEngine(connect, settings, secret, schema_version=args.schema_version)
            create_backup(engine, args.backup, args.manifest)
        else:
            restore_backup(connect, secret, settings, args.backup, args.manifest,
                           schema_version=args.schema_version)
    except Exception:
        # A commit may already have succeeded. Do not leak DSNs, file paths,
        # error text or secrets; keep all writers stopped and inspect offline.
        print('Maintenance failed or outcome is ambiguous; keep all writers stopped and inspect state before any retry.',
              file=sys.stderr)
        return 1
    if args.action == 'backup':
        print('Offline backup completed; verify both files before relying on them.')
    else:
        print('Offline restore completed; verify the selected state before starting writers.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
