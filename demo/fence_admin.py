#!/usr/bin/env python3
"""Operator CLI for the independent fencing authority; not disaster recovery.

The fence store must be controlled independently of the PostgreSQL data
directory. bind and resync are explicit state-accepting actions: they make
the database agree with the current fence tip and change nothing else.
Never log or publish DSNs, paths, secrets or raw errors.
"""
import argparse
import os
from pathlib import Path
import sys

from engine import policy
from service import parse_json


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='Independent fencing authority: show, verify, bind, resync, advance')
    parser.add_argument('--fence', required=True, help='absolute fence store path')
    parser.add_argument('--preset', choices=('basic', 'standard', 'hard'), default='basic')
    parser.add_argument('--config', help='current JSON policy override (bind/resync)')
    parser.add_argument('--schema-version', type=int, choices=(1, 2), default=1)
    parser.add_argument('--confirm-offline', action='store_true',
                        help='confirm all writers are stopped and drained for state-changing actions')
    sub = parser.add_subparsers(dest='action', required=True)
    sub.add_parser('show', help='print the current fence epoch and chain tip')
    sub.add_parser('verify', help='walk and authenticate the entire fence chain')
    sub.add_parser('bind', help='bind an unbound store to the current fence tip')
    sub.add_parser('resync', help='accept the current fence tip after a state event')
    sub.add_parser('advance', help='fence out every current database tip (writers stopped)')
    args = parser.parse_args(argv)
    if args.action in ('bind', 'resync', 'advance') and not args.confirm_offline:
        parser.error('state-changing fence actions require stopped and drained writers; pass --confirm-offline')
    if args.action in ('bind', 'resync') and not args.config:
        parser.error('--config is required for bind and resync')
    secret = os.environ.get('ARCHX_DEMO_SECRET', '').encode()
    if len(secret) < 32:
        parser.error('ARCHX_DEMO_SECRET (>= 32 bytes) is required')
    try:
        from fence import FenceStore
        store = FenceStore(args.fence, secret)
        if args.action == 'show':
            state = store.status()
            print('epoch=' + str(state['epoch']) + ' tip=' + state['tip'])
        elif args.action == 'verify':
            store.verify()
            print('Fence chain verified.')
        elif args.action == 'advance':
            store.advance('operator')
            print('Fence advanced; every prior database fence tip is now refused until an explicit rebind.')
        else:
            import psycopg
            from postgres_engine import PostgresEngine, rebind_fence
            if not os.environ.get('ARCHX_POSTGRES_DSN'):
                raise ValueError('ARCHX_POSTGRES_DSN is required')
            settings = policy(args.preset, parse_json(Path(args.config).read_bytes()))
            dsn = os.environ['ARCHX_POSTGRES_DSN']

            def connect():
                return psycopg.connect(dsn, connect_timeout=3)
            engine = PostgresEngine(connect, settings, secret,
                                    schema_version=args.schema_version, fence=store)
            rebind_fence(engine)
            print('Fence tip synchronized; fenced operations may proceed.')
    except Exception:
        # Never leak DSNs, file paths, error text or secrets; inspect state
        # offline before any retry.
        print('Fence action failed; inspect the store offline before any retry.', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
