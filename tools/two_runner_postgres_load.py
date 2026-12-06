#!/usr/bin/env python3
"""Synthetic two-VM HTTP load against one PostgreSQL primary over a test relay.

Only synthetic data/credentials. This is not a failover or maximum-capacity
benchmark. Contact files contain secrets and must be encrypted before upload.
"""
import argparse
import collections
from concurrent.futures import ThreadPoolExecutor
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
import two_runner_postgres_e2e as fixture
from postgres_engine import initialize
from engine import policy
from postgres_service_soak import call
from postgres_soak_report import hardware, sanitize_hardware

OVERRIDE = {'max_requests': 10000, 'history_seconds': 60}
SETTINGS = policy(override=OVERRIDE)
STAGE = 'startup'
RATE_PER_NODE = 26


def note(text, failure=False):
    print(f"::{('error' if failure else 'notice')} title=Two-runner synthetic load::{text}", flush=True)
    summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if summary:
        with open(summary, 'a', encoding='utf-8') as stream:
            stream.write('## Two-runner synthetic load\n\n' + text + '\n')


def connect_with_retry(factory, timeout=30):
    # A Quick Tunnel can publish its hostname before its route is ready.
    # Count only verified TLS/authenticated connections; never log errors.
    deadline = time.monotonic() + timeout
    while True:
        try:
            return factory()
        except Exception:
            if time.monotonic() >= deadline:
                raise RuntimeError('database connection did not become ready') from None
            time.sleep(.5)


def timed_start(db, epoch):
    now = float(db.execute('SELECT extract(epoch FROM clock_timestamp())').fetchone()[0]); db.commit()
    time.sleep(max(0, epoch - now))
    actual = float(db.execute('SELECT extract(epoch FROM clock_timestamp())').fetchone()[0]); db.commit()
    return round(actual - epoch, 3)


def drive(port, seconds, parity, start_offset):
    counts, latencies = collections.Counter(), []
    lock, slots = threading.Lock(), threading.BoundedSemaphore(256)
    started = time.monotonic()
    def operation(index, submitted):
        try:
            decision = call(port, 2 * index + parity)
            with lock:
                counts[decision] += 1
                latencies.append(time.monotonic() - submitted)
        finally:
            slots.release()
    with ThreadPoolExecutor(max_workers=64) as pool:
        for i in range(seconds * RATE_PER_NODE):
            delay = started + i / RATE_PER_NODE - time.monotonic()
            if delay > 0: time.sleep(delay)
            submitted = time.monotonic()
            if slots.acquire(blocking=False):
                pool.submit(operation, i, submitted)
            else:
                with lock: counts['overload'] += 1
        remaining = started + seconds - time.monotonic()
        if remaining > 0: time.sleep(remaining)
    wall = time.monotonic() - started
    latencies.sort()
    completed = sum(counts.values()) - counts['overload']
    return {'scheduled': seconds * RATE_PER_NODE, 'completed': completed,
            'decisions': dict(counts), 'wall_seconds': round(wall, 3),
            'p95_seconds': round(latencies[min(len(latencies)-1, int(len(latencies)*.95))], 6) if latencies else None,
            'start_offset_seconds': start_offset}


def read_json(value):
    if type(value) is not str or len(value) > 8192: raise ValueError('invalid result')
    data = json.loads(value)
    if not isinstance(data, dict): raise ValueError('invalid result')
    for key in ('scheduled', 'completed'):
        if type(data.get(key)) is not int or not 0 <= data[key] <= 1000000: raise ValueError('invalid count')
    for key in ('wall_seconds', 'p95_seconds', 'start_offset_seconds'):
        if type(data.get(key)) not in (int, float) or not math.isfinite(data[key]) or abs(data[key]) > 100000: raise ValueError('invalid timing')
    decisions = data.get('decisions')
    if not isinstance(decisions, dict) or not set(decisions) <= {'allow', 'rate_limited', 'storage_error', 'capacity_exceeded', 'transport_error', 'unexpected', 'overload'}:
        raise ValueError('invalid decisions')
    if any(type(x) is not int or not 0 <= x <= 1000000 for x in decisions.values()): raise ValueError('invalid decisions')
    return data


def evaluate(first, second, seconds, unavailable, recovered, recovery):
    total = first['completed'] + second['completed']
    allowed = first['decisions'].get('allow', 0) + second['decisions'].get('allow', 0)
    duration = max(first['wall_seconds'], second['wall_seconds']) + abs(first['start_offset_seconds'] - second['start_offset_seconds'])
    throughput = round(total / duration, 3) if duration > 0 else 0
    allowed_rate = round(allowed / duration, 3) if duration > 0 else 0
    valid = (all(result['scheduled'] == seconds * RATE_PER_NODE and result['scheduled'] == result['completed'] and
                 sum(result['decisions'].values()) == result['completed'] and set(result['decisions']) <= {'allow'}
                 for result in (first, second)) and
             duration > 0 and allowed / duration >= 50 and first['p95_seconds'] < 1 and second['p95_seconds'] < 1 and
             unavailable == 'storage_error' and recovered == 'allow' and recovery <= 30)
    return throughput, allowed_rate, valid


def host_note(label, db):
    info = hardware()
    info['postgres_server'] = str(db.execute('SHOW server_version').fetchone()[0]); db.commit()
    info = sanitize_hardware(info)
    note(f"{label} runner: {info['cpu_model']}; logical CPUs {info['logical_cpus']}; affinity CPUs {info['affinity_cpus']}; memory {info['memory_kib']} KiB; disk {info['disk_total_bytes']} bytes; {info['os']}; {info['architecture']}; Python {info['python']}; PostgreSQL server {info['postgres_server']}.")


def source(args):
    global STAGE
    root, cert = Path(args.directory), Path(args.cert)
    password, secret = secrets.token_hex(24), secrets.token_hex(32)
    STAGE = 'source database initialization'
    fixture.run_quiet(['sudo', '-u', 'postgres', 'psql', '-v', 'ON_ERROR_STOP=1'],
                      sql="CREATE ROLE archx_two_runner LOGIN PASSWORD '" + password + "';\nCREATE DATABASE archx_two_runner OWNER archx_two_runner;\n")
    factory = lambda: fixture.connection(5432, password, cert)
    initialize(factory, secret.encode('ascii'), SETTINGS)
    with factory() as db:
        db.execute('CREATE TABLE archx_load_control (id INT PRIMARY KEY, start_at DOUBLE PRECISION, first_result TEXT, second_result TEXT)')
        db.execute('INSERT INTO archx_load_control(id) VALUES (1)')
    service = relay = log = None
    try:
        STAGE = 'first application server startup'
        service, service_port = fixture.start_service(5432, password, secret, cert, root, override=OVERRIDE, sealed=False, trusted_proxy=True)
        STAGE = 'temporary relay startup'
        relay, log, host = fixture.start_relay(args.binary, root / 'relay.log')
        fixture.secret_file(root / 'contact.json', {'hostname': host, 'password': password, 'secret': secret,
                            'certificate_sha256': hashlib.sha256(cert.read_bytes()).hexdigest()})
        STAGE = 'first runner synchronization'
        with factory() as db:
            host_note('First', db)
            deadline = time.monotonic() + 180
            while time.monotonic() < deadline:
                row = db.execute('SELECT start_at FROM archx_load_control WHERE id=1').fetchone(); db.commit()
                if row[0] is not None: break
                time.sleep(.2)
            else: raise TimeoutError('peer did not start')
            offset = timed_start(db, row[0])
            STAGE = 'first runner workload'
            result = drive(service_port, args.seconds, 0, offset)
            db.execute('UPDATE archx_load_control SET first_result=%s WHERE id=1', (json.dumps(result),)); db.commit()
            deadline = time.monotonic() + 180
            while time.monotonic() < deadline:
                row = db.execute('SELECT second_result FROM archx_load_control WHERE id=1').fetchone(); db.commit()
                if row[0]: break
                time.sleep(.5)
            else: raise TimeoutError('peer result unavailable')
            peer_data = json.loads(row[0])
            if peer_data.get('done') is not True or type(peer_data.get('passed')) is not bool: raise ValueError('invalid final result')
            (root / 'result').write_text('ok' if peer_data['passed'] else 'fail', encoding='ascii')
            return 0 if peer_data['passed'] else 1
    finally:
        fixture.stop(service); fixture.stop(relay)
        if log: log.close()


def peer(args):
    global STAGE
    STAGE = 'encrypted rendezvous validation'
    contact = json.loads(Path(args.contact).read_text(encoding='utf-8'))
    hostname, password, secret, fingerprint = (contact[k] for k in ('hostname', 'password', 'secret', 'certificate_sha256'))
    if (not re.fullmatch(r'[a-z0-9-]{1,100}\.trycloudflare\.com', hostname) or not re.fullmatch(r'[0-9a-f]{48}', password) or
            not re.fullmatch(r'[0-9a-f]{64}', secret) or not re.fullmatch(r'[0-9a-f]{64}', fingerprint) or
            not hmac.compare_digest(hashlib.sha256(Path(args.cert).read_bytes()).hexdigest(), fingerprint)):
        raise ValueError('invalid rendezvous')
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0)); proxy_port = sock.getsockname()[1]
    proxy = service = db = None
    with tempfile.TemporaryDirectory() as tmp:
        try:
            STAGE = 'second runner relay startup'
            proxy = fixture.start_client(args.binary, hostname, proxy_port)
            factory = lambda: fixture.connection(proxy_port, password, args.cert)
            STAGE = 'verified TLS database connection'
            db = connect_with_retry(factory)
            host_note('Second', db)
            STAGE = 'second application server startup'
            service, port = fixture.start_service(proxy_port, password, secret, Path(args.cert), Path(tmp), override=OVERRIDE, sealed=False, trusted_proxy=True)
            start = float(db.execute('SELECT extract(epoch FROM clock_timestamp())').fetchone()[0]) + 20
            db.execute('UPDATE archx_load_control SET start_at=%s WHERE id=1', (start,)); db.commit()
            offset = timed_start(db, start)
            STAGE = 'second runner workload'
            second = drive(port, args.seconds, 1, offset)
            deadline = time.monotonic() + 180
            while time.monotonic() < deadline:
                row = db.execute('SELECT first_result FROM archx_load_control WHERE id=1').fetchone(); db.commit()
                if row[0]: break
                time.sleep(.5)
            else: raise TimeoutError('first result unavailable')
            first = read_json(row[0]); second = read_json(json.dumps(second))
            STAGE = 'controlled dependency outage and recovery'
            db.close(); db = None
            fixture.stop(proxy); proxy = None
            unavailable = call(port, 1)
            recovered = 'timeout'; recovery_started = time.monotonic()
            proxy = fixture.start_client(args.binary, hostname, proxy_port)
            while time.monotonic() - recovery_started < 30:
                recovered = call(port, 2)
                if recovered == 'allow': break
                if recovered not in ('storage_error', 'capacity_exceeded', 'transport_error'): break
                time.sleep(.1)
            recovery = round(time.monotonic() - recovery_started, 3)
            throughput, allowed_rate, valid = evaluate(first, second, args.seconds, unavailable, recovered, recovery)
            note(f"First runner: scheduled {first['scheduled']}, completed {first['completed']}, allowed {first['decisions'].get('allow', 0)}, p95 {first['p95_seconds']} s, duration {first['wall_seconds']} s, start offset {first['start_offset_seconds']} s.")
            note(f"Second runner: scheduled {second['scheduled']}, completed {second['completed']}, allowed {second['decisions'].get('allow', 0)}, p95 {second['p95_seconds']} s, duration {second['wall_seconds']} s, start offset {second['start_offset_seconds']} s.")
            for label, observed in (('First', first), ('Second', second)):
                counts = observed['decisions']
                note(f"{label} decision counts: allow {counts.get('allow', 0)}; rate_limited {counts.get('rate_limited', 0)}; storage_error {counts.get('storage_error', 0)}; capacity_exceeded {counts.get('capacity_exceeded', 0)}; transport_error {counts.get('transport_error', 0)}; unexpected {counts.get('unexpected', 0)}; overload {counts.get('overload', 0)}.")
            note(f"Offered 52 requests/s across two GitHub-hosted VMs; conservative combined completed {throughput} requests/s and allowed {allowed_rate} requests/s; stopped local relay outcome {unavailable}, recovery {recovered} in {recovery} s.")
            note('Synthetic test with two independent application VMs and one primary over a temporary public Cloudflare relay with verified PostgreSQL TLS. No primary failover, disaster recovery, production traffic, maximum-capacity or provider uptime guarantee is established.')
            note(('Workload and outage assertions passed' if valid else 'Workload or outage assertions failed') + ('; selected two-hour duration met.' if args.seconds >= 7200 else '; short run is not two-hour evidence.'), failure=not valid)
            db = factory()
            db.execute('UPDATE archx_load_control SET second_result=%s WHERE id=1', (json.dumps({'done': True, 'passed': valid}),)); db.commit()
            return 0 if valid else 1
        finally:
            if db: db.close()
            fixture.stop(service); fixture.stop(proxy)


def await_source(path, seconds):
    deadline = time.monotonic() + seconds + 400
    while time.monotonic() < deadline:
        try: value = Path(path).read_text(encoding='ascii')
        except OSError: time.sleep(1); continue
        if value == 'ok':
            note('The peer reported that synthetic workload and controlled-outage assertions passed; see the peer job for metrics.')
            return 0
        if value == 'fail':
            note('The peer reported that the synthetic workload or recovery assertions failed; see the peer job for metrics.', failure=True)
            return 1
        break
    raise RuntimeError('peer workload did not pass')


def main():
    p = argparse.ArgumentParser(); sub = p.add_subparsers(dest='command', required=True)
    for cmd in ('source', 'peer', 'await-source'):
        q = sub.add_parser(cmd); q.add_argument('--seconds', type=int, required=True)
        if cmd == 'source': q.add_argument('--directory', required=True); q.add_argument('--cert', required=True); q.add_argument('--binary', required=True)
        if cmd == 'peer': q.add_argument('--contact', required=True); q.add_argument('--cert', required=True); q.add_argument('--binary', required=True)
        if cmd == 'await-source': q.add_argument('--result', required=True)
    args = p.parse_args()
    try:
        if not 1 <= args.seconds <= 7200: raise ValueError('invalid duration')
        if args.command == 'source': return source(args)
        if args.command == 'peer': return peer(args)
        return await_source(args.result, args.seconds)
    except Exception:
        if args.command == 'source':
            try: (Path(args.directory) / 'result').write_text('fail', encoding='ascii')
            except OSError: pass
        note('The two-runner synthetic load did not complete at ' + STAGE + '; no workload, recovery or failover pass is established. Contact details and error text are withheld.', failure=True)
        return 1


if __name__ == '__main__': raise SystemExit(main())
