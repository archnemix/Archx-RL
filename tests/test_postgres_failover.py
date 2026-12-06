"""Opt-in local physical PostgreSQL async failover NEGATIVE test.

Runs two disposable PostgreSQL servers on one host and no network. It checks
that ordinary stale promotion is rejected, and that rewriting the database-side
marker can resurrect a nonce and lose quota. It is not an independent fence,
real multi-host partition, or production release evidence.
"""
import os
import sqlite3
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'demo'))
from engine import policy
from postgres_engine import PostgresEngine, PostgresReplay, initialize
from replay import ReplayUnavailable
from signal_validation import synthetic_signal

SECRET = b'synthetic-failover-secret-at-least-32-bytes'
SETTINGS = policy(override={'max_requests': 5, 'history_seconds': 60})
BODY = {'signals': {'machine_id': synthetic_signal('machine_id', 'failover')}}
PEER = '192.0.2.83'


@unittest.skipUnless(os.environ.get('ARCHX_ENABLE_PG_FAILOVER') == '1', 'disposable PostgreSQL failover fixture not enabled')
class PhysicalFailoverTests(unittest.TestCase):
    def test_stale_promotion_fails_closed_unless_operator_bypasses_fence(self):
        import psycopg
        binary = Path(os.environ['ARCHX_PG_BIN'])
        with tempfile.TemporaryDirectory(prefix='archx-failover-') as directory:
            root = Path(directory)
            primary, replica = root / 'primary', root / 'replica'
            psock, rsock = root / 'p', root / 'r'
            psock.mkdir(mode=0o700); rsock.mkdir(mode=0o700)
            active = set()
            def command(name, *args, timeout=45):
                subprocess.run([str(binary / name), *map(str, args)], stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, check=True, timeout=timeout)
            def start(path, sock):
                command('pg_ctl', '-D', path, '-l', root / (path.name + '.log'),
                        '-o', '-k ' + str(sock) + ' -h "" -p 5432', '-w', 'start')
                active.add(path)
            def stop(path):
                if path in active:
                    command('pg_ctl', '-D', path, '-m', 'fast', '-w', 'stop')
                    active.remove(path)
            def primary_connect():
                return psycopg.connect(host=str(psock), port=5432, user='postgres', dbname='postgres', connect_timeout=3)
            def replica_connect():
                return psycopg.connect(host=str(rsock), port=5432, user='postgres', dbname='postgres', connect_timeout=3)
            try:
                command('initdb', '-D', primary, '-U', 'postgres', '--auth=trust', '--no-locale', '--encoding=UTF8')
                start(primary, psock)
                initialize(primary_connect, SECRET, SETTINGS)
                engine = PostgresEngine(primary_connect, SETTINGS, SECRET)
                nonce = PostgresReplay(engine).issue(PEER)
                # Copy a genuine physical standby *before* later commits.
                command('pg_basebackup', '-D', replica, '-h', psock, '-p', '5432', '-U', 'postgres',
                        '-R', '-X', 'stream', timeout=90)
                start(replica, rsock)
                with replica_connect() as db:
                    self.assertTrue(db.execute('SELECT pg_is_in_recovery()').fetchone()[0])
                    self.assertEqual(db.execute('SELECT count(*) FROM archx_experimental_v1.replay_challenges_v1').fetchone()[0], 1)
                # Stop replication before the later primary commits, simulating
                # an out-of-date replica at the moment a primary is lost.
                stop(replica)
                self.assertTrue(PostgresReplay(engine).consume(nonce, PEER))
                for _ in range(5): self.assertEqual(engine.check(BODY, PEER)['decision'], 'allow')
                stop(primary)
                start(primary, psock)
                self.assertEqual(engine.check(BODY, PEER)['decision'], 'rate_limited')
                self.assertFalse(PostgresReplay(engine).consume(nonce, PEER))
                stop(primary)
                start(replica, rsock)
                command('pg_ctl', '-D', replica, '-w', 'promote')
                with replica_connect() as db:
                    self.assertFalse(db.execute('SELECT pg_is_in_recovery()').fetchone()[0])
                # Ordinary promotion changes the timeline and must fail closed
                # both for existing clients and a newly started instance.
                engine._factory = replica_connect
                self.assertEqual(engine.check(BODY, PEER)['decision'], 'storage_error')
                with self.assertRaises(ReplayUnavailable): PostgresReplay(engine).consume(nonce, PEER)
                with self.assertRaises(sqlite3.DatabaseError): PostgresEngine(replica_connect, SETTINGS, SECRET)
                # Negative evidence: a dishonest operator can rewrite the
                # database-side marker; it is not an independent leader fence.
                with replica_connect() as db:
                    db.execute("UPDATE archx_experimental_v1.meta SET value=substring(pg_walfile_name(pg_current_wal_lsn()),1,8) WHERE name='cluster_timeline'")
                promoted = PostgresEngine(replica_connect, SETTINGS, SECRET)
                self.assertTrue(PostgresReplay(promoted).consume(nonce, PEER))
                self.assertEqual(promoted.check(BODY, PEER)['decision'], 'allow')
            finally:
                for path in (replica, primary):
                    if path in active:
                        try: stop(path)
                        except (OSError, subprocess.SubprocessError): pass


if __name__ == '__main__': unittest.main(verbosity=2)
