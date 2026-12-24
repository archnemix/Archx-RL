"""Fenced single-primary PostgreSQL backup and freshness-verified restore.

This is NOT failover or disaster recovery. It requires the same correctly
fenced primary to survive, an operator who stops and drains every writer
before the backup and keeps them drained through the restore, a trusted
database and trusted clocks. The restore refuses a different or recovered
cluster, any archx operation between the backup and the restore (the guard
last_time must match exactly), a missing or altered schema, a wrong secret,
policy or schema version, and a corrupt, partial or modified backup file.

The restore preserves quota, history and replay rows exactly as of the
backup and advances the maintenance generation to a fresh random value; it
never recreates an old generation, identity or anchor and never resets
stored quotas. It restores rows inside an existing schema only: a dropped
schema, a rebuilt or cloned primary, host loss and an unfenced writer are
explicitly out of scope. A lost commit response is ambiguous; inspect the
state, and note that a successful restore is never retried because the
freshness check refuses the next attempt.
"""
import hashlib
import hmac
import json
import math
import os
import threading

import sqlite3

from frozen_backup import _open_private, _parent, _sync_dir
from postgres_engine import (_Connection, _SCHEMA, _new_generation,
                            _settings, _validate_maintenance_relations,
                            _validated_database_identity, prepare_connection)
from postgres_engine import PostgresEngine

_DOMAIN = b'archx-postgres-backup-v1\0'
_TABLES = ('guard', 'meta', 'windows', 'observations', 'signals',
           'replay_challenges_v1')
_COLUMNS = {
    'guard': ('id', 'last_time'),
    'meta': ('name', 'value'),
    'windows': ('key', 'start', 'count'),
    'observations': ('id', 'expires', 'fingerprint'),
    'signals': ('observation_id', 'name', 'token'),
    'replay_challenges_v1': ('token', 'peer', 'expires'),
}
_ORDER = {
    'guard': 'id', 'meta': 'name', 'windows': 'key', 'observations': 'id',
    'signals': 'observation_id, name', 'replay_challenges_v1': 'token',
}


def _tag(secret, digest):
    return hmac.new(secret, _DOMAIN + bytes.fromhex(digest), hashlib.sha256).hexdigest()


def _read_private(path):
    fd = _open_private(path)
    try:
        chunks = []
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            chunks.append(chunk)
        return b''.join(chunks)
    finally:
        os.close(fd)


def _manifest(path, secret, digest):
    raw = _read_private(path)
    try:
        value = json.loads(raw)
        if (len(raw) > 1024 or type(value) is not dict or set(value) != {'version', 'sha256', 'tag'} or
                type(value['version']) is not int or isinstance(value['version'], bool) or
                value['version'] != 1 or
                any(type(value[k]) is not str or len(value[k]) != 64 or
                    any(c not in '0123456789abcdef' for c in value[k]) for k in ('sha256', 'tag')) or
                not hmac.compare_digest(value['sha256'], digest) or
                not hmac.compare_digest(value['tag'], _tag(secret, digest))):
            raise ValueError()
    except (ValueError, TypeError, UnicodeError):
        raise ValueError('Backup authentication failed') from None


def _finite(value):
    return type(value) in (int, float) and not isinstance(value, bool) and math.isfinite(value)


def _hex64(value):
    return type(value) is str and len(value) == 64 and all(c in '0123456789abcdef' for c in value)


def _identity_parts(value):
    if (type(value) is not dict or set(value) != {'system', 'timeline'} or
            type(value['system']) is not str or not value['system'].isascii() or
            not value['system'].isdecimal() or not 1 <= len(value['system']) <= 24 or
            type(value['timeline']) is not str or len(value['timeline']) != 8 or
            any(c not in '0123456789ABCDEF' for c in value['timeline'])):
        raise ValueError('Backup identity is invalid')
    return value['system'], value['timeline']


def _rows_valid(dump):
    rows = dump['rows']
    if type(rows) is not dict or set(rows) != set(_TABLES):
        raise ValueError('Backup table set is invalid')
    for name in _TABLES:
        table = rows[name]
        if type(table) is not list or any(type(row) is not list or len(row) != len(_COLUMNS[name]) for row in table):
            raise ValueError('Backup rows are invalid')
    if len(rows['guard']) != 1 or rows['guard'][0][0] != 1 or rows['guard'][0][1] != dump['last_time']:
        raise ValueError('Backup guard row is invalid')
    if dump['last_time'] is not None and not _finite(dump['last_time']):
        raise ValueError('Backup guard time is invalid')
    meta = {}
    for name, value in rows['meta']:
        if type(name) is not str or type(value) is not str or name in meta:
            raise ValueError('Backup metadata rows are invalid')
        meta[name] = value
    if meta != dump['meta']:
        raise ValueError('Backup metadata rows are invalid')
    windows = set()
    for key, start, count in rows['windows']:
        if type(key) is not str or key in windows or not _finite(start) or type(count) is not int or isinstance(count, bool):
            raise ValueError('Backup quota rows are invalid')
        windows.add(key)
    observed = set()
    for row_id, expires, fingerprint in rows['observations']:
        if (type(row_id) is not int or isinstance(row_id, bool) or row_id < 1 or row_id in observed or
                not _finite(expires) or type(fingerprint) is not str or not fingerprint):
            raise ValueError('Backup observation rows are invalid')
        observed.add(row_id)
    signals = set()
    for observation_id, name, token in rows['signals']:
        if (type(observation_id) is not int or observation_id not in observed or
                type(name) is not str or not name or type(token) is not str or not token or
                (observation_id, name, token) in signals):
            raise ValueError('Backup signal rows are invalid')
        signals.add((observation_id, name, token))
    challenges = set()
    for token, peer, expires in rows['replay_challenges_v1']:
        if (type(token) is not str or not token or token in challenges or type(peer) is not str or not peer or
                not _finite(expires)):
            raise ValueError('Backup replay rows are invalid')
        challenges.add(token)


def _validated_dump(raw, checks, identity=None):
    try:
        dump = json.loads(raw)
    except (ValueError, TypeError, UnicodeError):
        raise ValueError('Backup file is not valid JSON') from None
    if (type(dump) is not dict or set(dump) != {'version', 'schema_version', 'last_time', 'identity', 'meta', 'rows'} or
            type(dump['version']) is not int or isinstance(dump['version'], bool) or dump['version'] != 1 or
            type(dump['schema_version']) is not int or isinstance(dump['schema_version'], bool) or
            dump['schema_version'] not in (1, 2)):
        raise ValueError('Backup format is invalid')
    identity_parts = _identity_parts(dump['identity'])
    meta = dump['meta']
    if type(meta) is not dict or set(meta) != set(checks) | {'generation', 'cluster_system', 'cluster_timeline'}:
        raise ValueError('Backup metadata is invalid')
    for key, value in checks.items():
        if meta.get(key) != value:
            raise ValueError('Backup secret, policy or schema does not match')
    if meta['schema'] != 'postgres-experimental-v' + str(dump['schema_version']):
        raise ValueError('Backup schema version is inconsistent')
    if not _hex64(meta['generation']):
        raise ValueError('Backup generation is invalid')
    if meta['cluster_system'] != identity_parts[0] or meta['cluster_timeline'] != identity_parts[1]:
        raise ValueError('Backup identity is inconsistent')
    if identity is not None and identity_parts != identity:
        raise ValueError('Backup identity does not match the source store')
    _rows_valid(dump)
    return dump


def create_backup(engine, backup_path, manifest_path):
    """Snapshot a healthy fenced store to an authenticated backup file.

    The operator must stop and drain ALL writers first. The backup runs under
    the global guard lock so it is atomic with respect to other operations,
    and records the guard last_time that a later restore requires to be
    unchanged. The manifest authenticates bytes, not freshness. Failure after
    publication can leave an incomplete pair; never restore one file alone.
    """
    if type(engine) is not PostgresEngine:
        raise ValueError('Experimental PostgreSQL engine required')
    backup, manifest = map(_parent, (backup_path, manifest_path))
    if backup == manifest or os.path.lexists(backup) or os.path.lexists(manifest):
        raise ValueError('Backup and manifest must be distinct new paths')
    con = engine.connect()
    try:
        engine._begin_writer(con)
        _validate_maintenance_relations(con)
        rows = {}
        for name in _TABLES:
            columns = ', '.join(_COLUMNS[name])
            rows[name] = [list(row) for row in con.execute(
                f'SELECT {columns} FROM {_SCHEMA}.{name} ORDER BY {_ORDER[name]}').fetchall()]
        # The independent fence tip never travels in a backup: a restored
        # store must come back unbound and require an explicit operator
        # rebind before any fenced operation, instead of silently inheriting
        # a stale or forged fence relationship.
        rows['meta'] = [row for row in rows['meta'] if row[0] != 'fence_tip']
        meta = dict(rows['meta'])
        expected = dict(engine._checks, generation=meta.get('generation'),
                        cluster_system=engine._identity[0],
                        cluster_timeline=engine._identity[1])
        if meta != expected or not _hex64(meta.get('generation', '')):
            raise sqlite3.DatabaseError('Experimental PostgreSQL metadata mismatch')
        dump = {'version': 1, 'schema_version': engine.schema_version,
                'last_time': rows['guard'][0][1],
                'identity': {'system': engine._identity[0], 'timeline': engine._identity[1]},
                'meta': meta, 'rows': rows}
        _validated_dump(json.dumps(dump, sort_keys=True, separators=(',', ':')).encode('utf-8'),
                        engine._checks, engine._identity)
        con.commit()
    except BaseException:
        con.rollback()
        raise
    finally:
        con.close()
    payload = json.dumps(dump, sort_keys=True, separators=(',', ':')).encode('utf-8')
    digest = hashlib.sha256(payload).hexdigest()
    fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, 'wb') as out:
        out.write(payload)
        out.flush()
        os.fsync(out.fileno())
    _sync_dir(backup.parent)
    record = json.dumps({'version': 1, 'sha256': digest, 'tag': _tag(engine.secret, digest)},
                        sort_keys=True, separators=(',', ':')).encode('ascii')
    fd = os.open(manifest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, 'wb') as out:
        out.write(record)
        out.flush()
        os.fsync(out.fileno())
    _sync_dir(manifest.parent)


def _windows_constraints(con):
    return {row[0] for row in con.execute(
        "SELECT conname FROM pg_catalog.pg_constraint "
        "WHERE conrelid = 'archx_experimental_v1.windows'::regclass").fetchall()}


def restore_backup(connect, secret, settings, backup_path, manifest_path, *,
                   schema_version=1, max_entries=10000, ttl=120,
                   capacity=10000, per_peer=5):
    """Restore an authenticated backup into the same fenced primary's schema.

    All writers must be stopped and drained and must remain stopped until the
    restored state is verified and exactly one new set of workers is started.
    The cluster identity must match the backup, the relation inventory and
    windows constraints must be intact, and guard last_time must equal the
    backed-up value exactly: any operation since the backup makes the restore
    stale and it is refused without mutation. Quota, history and replay rows
    are preserved as of the backup; the maintenance generation advances to a
    fresh value so stale workers fail closed. A commit error may be
    ambiguous; keep writers stopped and inspect before any retry.
    """
    if not callable(connect):
        raise ValueError('Connection factory required')
    if not isinstance(secret, bytes) or len(secret) < 32:
        raise ValueError('Persistent secret must be at least 32 bytes')
    checks = _settings(secret, settings, max_entries, ttl, capacity, per_peer, schema_version)
    backup, manifest = map(_parent, (backup_path, manifest_path))
    if backup == manifest:
        raise ValueError('Backup and manifest must be distinct paths')
    payload = _read_private(backup)
    _manifest(manifest, secret, hashlib.sha256(payload).hexdigest())
    dump = _validated_dump(payload, checks)
    raw = None
    try:
        raw = connect()
        prepare_connection(raw)
        con = _Connection(raw, threading.local())
        try:
            row = con.execute("SELECT pg_is_in_recovery(), "
                              "(SELECT system_identifier::text FROM pg_control_system()), "
                              "pg_walfile_name(pg_current_wal_lsn())").fetchone()
            if _validated_database_identity(*row) != _identity_parts(dump['identity']):
                raise sqlite3.DatabaseError('Experimental PostgreSQL restore target mismatch')
            _validate_maintenance_relations(con)
            expected_constraints = {'windows_pkey'}
            if dump['schema_version'] == 2:
                expected_constraints.add('windows_count_nonnegative')
            if _windows_constraints(con) != expected_constraints:
                raise sqlite3.DatabaseError('Experimental PostgreSQL restore schema mismatch')
            guard = con.execute('SELECT last_time FROM guard WHERE id=? FOR UPDATE', (1,)).fetchone()
            if guard is None:
                raise sqlite3.DatabaseError('Experimental PostgreSQL guard row missing')
            if guard[0] != dump['last_time']:
                raise sqlite3.DatabaseError('Experimental PostgreSQL operations changed since backup')
            generation = _new_generation(dump['meta']['generation'])
            identity_parts = _identity_parts(dump['identity'])
            meta = dict(dump['meta'], generation=generation,
                        cluster_system=identity_parts[0], cluster_timeline=identity_parts[1])
            for name in ('signals', 'observations', 'windows', 'replay_challenges_v1', 'meta'):
                con.execute(f'DELETE FROM {_SCHEMA}.{name}')
            con.executemany(f'INSERT INTO {_SCHEMA}.meta(name,value) VALUES(?,?)',
                            sorted(meta.items()))
            con.executemany(f'INSERT INTO {_SCHEMA}.windows(key,start,count) VALUES(?,?,?)',
                            dump['rows']['windows'])
            con.executemany(f'INSERT INTO {_SCHEMA}.observations(id,expires,fingerprint) '
                            'OVERRIDING SYSTEM VALUE VALUES(?,?,?)',
                            dump['rows']['observations'])
            con.executemany(f'INSERT INTO {_SCHEMA}.signals(observation_id,name,token) VALUES(?,?,?)',
                            dump['rows']['signals'])
            con.executemany(f'INSERT INTO {_SCHEMA}.replay_challenges_v1(token,peer,expires) VALUES(?,?,?)',
                            dump['rows']['replay_challenges_v1'])
            con.execute("SELECT setval(pg_get_serial_sequence('archx_experimental_v1.observations', 'id'), "
                        "COALESCE((SELECT max(id) FROM archx_experimental_v1.observations), 0) + 1, false)")
            expected_meta = dict(checks, generation=generation,
                                 cluster_system=identity_parts[0],
                                 cluster_timeline=identity_parts[1])
            if dict(con.execute('SELECT name,value FROM meta').fetchall()) != expected_meta:
                raise sqlite3.DatabaseError('Experimental PostgreSQL restored metadata mismatch')
            _validate_maintenance_relations(con)
            now = con.execute('SELECT EXTRACT(EPOCH FROM clock_timestamp())::double precision').fetchone()[0]
            if (type(now) is not float or not math.isfinite(now) or now <= 0 or
                    (guard[0] is not None and (not math.isfinite(guard[0]) or now < guard[0]))):
                raise sqlite3.DatabaseError('Experimental PostgreSQL clock unavailable')
            con.execute('UPDATE guard SET last_time=? WHERE id=?', (now, 1))
            con.commit()
        except BaseException:
            con.rollback()
            raise
        finally:
            con.close()
    except sqlite3.DatabaseError:
        raise
    except Exception:
        raise sqlite3.DatabaseError('Experimental PostgreSQL restore unavailable') from None
    finally:
        if raw is not None:
            try:
                raw.close()
            except Exception:
                pass
