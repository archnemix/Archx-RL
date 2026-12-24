#!/usr/bin/env python3
"""Offline experimental SQLite maintenance CLI; not disaster recovery.

All old and new workers must be stopped and drained. The freeze protocol also
requires an independently controlled, non-rollbackable anchor. Never log or
publish database contents, secrets, paths, anchors, or backups.
"""
import argparse
import os
import sys
from pathlib import Path

from engine import policy
from sqlite_engine import SQLiteEngine


def _policy(preset, config):
    from service import parse_json
    override = parse_json(Path(config).read_bytes()) if config else None
    return policy(preset, override)


def main(argv=None):
    parser = argparse.ArgumentParser(description='Experimental offline SQLite maintenance; stop and drain ALL writers first')
    parser.add_argument('--confirm-offline', action='store_true', help='confirm all old and new writers are stopped and drained')
    parser.add_argument('--preset', choices=('basic', 'standard', 'hard'), default='basic')
    parser.add_argument('--config', help='JSON override for the current database policy')
    sub = parser.add_subparsers(dest='action', required=True)
    migrate = sub.add_parser('policy', help='change supported thresholds without resetting stored state')
    migrate.add_argument('--db', required=True)
    migrate.add_argument('--target-config', required=True)
    migrate.add_argument('--allow-weakening', action='store_true')
    migrate.add_argument('--key-version', help='exact existing key version for a versioned schema-3 store')
    schema = sub.add_parser('empty-schema', help='transition a completely empty schema 2/3 store')
    schema.add_argument('--db', required=True)
    schema.add_argument('--source', type=int, choices=(2, 3), required=True)
    schema.add_argument('--target', type=int, choices=(2, 3), required=True)
    freeze = sub.add_parser('freeze', help='freeze the current database and produce an anchored offline copy')
    freeze.add_argument('--db', required=True)
    freeze.add_argument('--backup', required=True)
    freeze.add_argument('--anchor', required=True)
    restore = sub.add_parser('restore', help='restore a currently frozen anchored copy to a new path')
    restore.add_argument('--backup', required=True)
    restore.add_argument('--anchor', required=True)
    restore.add_argument('--destination', required=True)
    resume = sub.add_parser('resume', help='consume anchor and resume exactly one frozen database')
    resume.add_argument('--db', required=True)
    resume.add_argument('--anchor', required=True)
    backup = sub.add_parser('quarantine-backup', help='create an authenticated snapshot for an eventual full-outage restore')
    backup.add_argument('--db', required=True)
    backup.add_argument('--backup', required=True)
    backup.add_argument('--manifest', required=True)
    quarantine = sub.add_parser('quarantine-restore', help='wait out all state lifetimes and restore a stale authenticated snapshot')
    quarantine.add_argument('--backup', required=True)
    quarantine.add_argument('--manifest', required=True)
    quarantine.add_argument('--destination', required=True)
    quarantine.add_argument('--confirm-bounds', action='store_true', help='confirm policy, secret, past state lifetimes, clocks and complete writer fencing as documented')
    args = parser.parse_args(argv)
    if not args.confirm_offline:
        parser.error('all writers must be stopped and drained; explicitly confirm offline maintenance')
    if args.action == 'quarantine-restore' and not args.confirm_bounds:
        parser.error('quarantine restore requires explicit confirmation of the documented state bounds and writer fencing')
    secret = os.environ.get('ARCHX_DEMO_SECRET', '').encode()
    if len(secret) < 32:
        parser.error('ARCHX_DEMO_SECRET must contain at least 32 bytes')
    try:
        settings = _policy(args.preset, args.config)
        if args.action == 'empty-schema':
            from empty_schema_migration import migrate_empty_schema
            migrate_empty_schema(args.db, secret, settings, source=args.source, target=args.target)
        elif args.action == 'restore':
            from frozen_backup import restore_frozen
            restore_frozen(args.backup, args.anchor, args.destination, secret, settings)
        elif args.action == 'quarantine-restore':
            from quarantine_backup import restore_after_quarantine
            print('Waiting through the full uninterrupted quarantine; keep all writers stopped.', flush=True)
            restore_after_quarantine(args.backup, args.manifest, args.destination, secret, settings)
        else:
            if args.action == 'policy' and args.key_version is not None:
                from versioned_key_rotation import VersionedSQLiteEngine
                engine = VersionedSQLiteEngine(args.db, settings, secret, key_version=args.key_version,
                                               open_mode='open-existing')
            else:
                engine = SQLiteEngine(args.db, settings, secret, open_mode='open-existing')
            if args.action == 'policy':
                from policy_migration import switch_policy
                switch_policy(engine, _policy(args.preset, args.target_config), allow_weakening=args.allow_weakening)
            elif args.action == 'freeze':
                from frozen_backup import freeze_and_backup
                freeze_and_backup(engine, args.backup, args.anchor)
            elif args.action == 'quarantine-backup':
                from quarantine_backup import create_backup
                create_backup(engine, args.backup, args.manifest)
            else:
                from frozen_backup import resume_frozen
                resume_frozen(engine, args.anchor)
    except Exception:
        # Never output error details; DB driver exceptions can contain sensitive
        # paths. A failure may be after commit/anchor consumption. Do not retry
        # or unfreeze automatically; keep workers stopped and investigate.
        print('Maintenance failed or outcome is ambiguous; keep all writers stopped and inspect state before any retry.', file=sys.stderr)
        return 1
    print('Offline maintenance operation completed; follow the documented verification and writer-fencing procedure.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
