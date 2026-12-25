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
from postgres_wait_sampler import WaitSampler, validate as validate_wait_samples

OVERRIDE = {'max_requests': 10000, 'history_seconds': 60}
SETTINGS = policy(override=OVERRIDE)
STAGE = 'startup'
RATE_PER_NODE = 26
# R.2 rerun trigger: unchanged behavior, record that a fresh two-runner sample is requested.
CONNECTION_FAILURES = collections.Counter()
LAST_MEASUREMENT = None
CLIENT_DIAGNOSTICS = None


def note(text, failure=False):
    print(f"::{('error' if failure else 'notice')} title=Two-runner synthetic load::{text}", flush=True)
    summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if summary:
        with open(summary, 'a', encoding='utf-8') as stream:
            stream.write('## Two-runner synthetic load\n\n' + text + '\n')


class RelayProcessExited(RuntimeError):
    pass


def connection_failure_category(exc):
    if isinstance(exc, RelayProcessExited): return 'local_relay_process_exited'
    # Only fixed categories leave this function. Raw provider and database
    # exception text can contain hostnames, credentials or other private data.
    text = str(exc).lower()
    if 'password authentication failed' in text: return 'authentication_failed'
    if 'certificate verify failed' in text or 'certificate verification failed' in text or 'server certificate' in text:
        return 'certificate_verification_failed'
    if 'server does not support ssl' in text: return 'tls_not_supported'
    if 'connection refused' in text: return 'connection_refused'
    if 'timeout expired' in text or 'timed out' in text: return 'connection_timeout'
    if 'connection closed' in text or 'closed the connection' in text or 'connection reset' in text:
        return 'connection_closed'
    if 'ssl error' in text: return 'tls_error'
    return 'other_or_unknown'


def connect_with_retry(factory, timeout=120):
    # A Quick Tunnel can publish its hostname before its route is ready.
    # Count only verified TLS/authenticated connections; never log raw errors.
    deadline = time.monotonic() + timeout
    failures = collections.Counter()
    while True:
        try:
            return factory()
        except Exception as exc:
            category = connection_failure_category(exc)
            failures[category] += 1
            CONNECTION_FAILURES[category] += 1
            if time.monotonic() >= deadline:
                note('Verified database connection retries exhausted; fixed failure categories: ' +
                     ', '.join(f'{key}={failures[key]}' for key in sorted(failures)), failure=True)
                raise RuntimeError('database connection did not become ready') from None
            time.sleep(.5)


def timed_start(db, epoch):
    now = float(db.execute('SELECT extract(epoch FROM clock_timestamp())').fetchone()[0]); db.commit()
    time.sleep(max(0, epoch - now))
    actual = float(db.execute('SELECT extract(epoch FROM clock_timestamp())').fetchone()[0]); db.commit()
    return round(actual - epoch, 3)


def drive(port, seconds, parity, start_offset, rate=RATE_PER_NODE):
    """Count completions by full one-second bins relative to a shared start.

    The cross-runner clock alignment is approximate; completion times use each
    runner's monotonic clock. Include idle bins and the queue-drain period.
    """
    counts, latencies = collections.Counter(), []
    completed_bins, allowed_bins = [], []
    lock, slots = threading.Lock(), threading.BoundedSemaphore(256)
    started = time.monotonic()

    def operation(index, submitted):
        try:
            decision = call(port, 2 * index + parity)
            completed_at = time.monotonic()
            with lock:
                counts[decision] += 1
                latencies.append(completed_at - submitted)
                bucket = max(0, int(math.floor(completed_at - started + start_offset)))
                if bucket >= 8000:
                    raise ValueError('workload exceeded measurement bound')
                while len(completed_bins) <= bucket:
                    completed_bins.append(0); allowed_bins.append(0)
                completed_bins[bucket] += 1
                if decision == 'allow': allowed_bins[bucket] += 1
        finally:
            slots.release()

    if type(rate) not in (int, float) or not math.isfinite(rate) or rate <= 0:
        raise ValueError('invalid offered rate')
    offered = int(round(seconds * rate))
    if offered < 1: raise ValueError('offered rate too low for the requested duration')
    with ThreadPoolExecutor(max_workers=64) as pool:
        failures = []
        for i in range(offered):
            delay = started + i / rate - time.monotonic()
            if delay > 0: time.sleep(delay)
            submitted = time.monotonic()
            if slots.acquire(blocking=False):
                future = pool.submit(operation, i, submitted)
                def record_failure(done):
                    if done.exception() is not None:
                        with lock: failures.append(True)
                future.add_done_callback(record_failure)
            else:
                with lock: counts['overload'] += 1
        remaining = started + seconds - time.monotonic()
        if remaining > 0: time.sleep(remaining)
    if failures: raise ValueError('workload measurement failed')
    wall = time.monotonic() - started
    latencies.sort()
    completed = sum(counts.values()) - counts['overload']
    return {'scheduled': offered, 'completed': completed,
            'decisions': dict(counts), 'wall_seconds': round(wall, 3),
            'p95_seconds': round(latencies[min(len(latencies)-1, int(len(latencies)*.95))], 6) if latencies else None,
            'start_offset_seconds': start_offset,
            'completed_bins': completed_bins, 'allowed_bins': allowed_bins}


def read_json(value):
    if type(value) is not str or len(value) > 200000: raise ValueError('invalid result')
    data = json.loads(value)
    if not isinstance(data, dict): raise ValueError('invalid result')
    for key in ('scheduled', 'completed'):
        if type(data.get(key)) is not int or not 0 <= data[key] <= 1000000: raise ValueError('invalid count')
    for key in ('wall_seconds', 'start_offset_seconds'):
        if type(data.get(key)) not in (int, float) or not math.isfinite(data[key]) or abs(data[key]) > 100000: raise ValueError('invalid timing')
    p95 = data.get('p95_seconds')
    if p95 is not None and (type(p95) not in (int, float) or not math.isfinite(p95) or not 0 <= p95 <= 100000):
        raise ValueError('invalid latency')
    decisions = data.get('decisions')
    if not isinstance(decisions, dict) or not set(decisions) <= {'allow', 'rate_limited', 'storage_error', 'capacity_exceeded', 'transport_error', 'unexpected', 'overload'}:
        raise ValueError('invalid decisions')
    if any(type(x) is not int or not 0 <= x <= 1000000 for x in decisions.values()): raise ValueError('invalid decisions')
    for key in ('completed_bins', 'allowed_bins'):
        bins = data.get(key)
        if not isinstance(bins, list) or len(bins) > 8000 or any(type(x) is not int or not 0 <= x <= 100000 for x in bins):
            raise ValueError('invalid one-second bins')
    if (len(data['completed_bins']) != len(data['allowed_bins']) or
            any(a > c for a, c in zip(data['allowed_bins'], data['completed_bins'])) or
            sum(data['completed_bins']) != data['completed'] or
            sum(data['allowed_bins']) != decisions.get('allow', 0)):
        raise ValueError('inconsistent one-second bins')
    if not isinstance(data.get('runner', {}), dict): raise ValueError('invalid runner metadata')
    result = {**{key: data[key] for key in ('scheduled', 'completed', 'decisions', 'wall_seconds',
                                          'p95_seconds', 'start_offset_seconds', 'completed_bins', 'allowed_bins')},
              'runner': sanitize_hardware(data.get('runner', {}))}
    if 'database_wait_samples' in data:
        result['database_wait_samples'] = validate_wait_samples(data['database_wait_samples'])
    return result


def per_second_stats(first, second):
    """Approximate combined one-second windows; drop only the partial tail."""
    full_seconds = int(math.floor(max(first['wall_seconds'] + first['start_offset_seconds'],
                                      second['wall_seconds'] + second['start_offset_seconds'])))
    if not 1 <= full_seconds <= 8000: raise ValueError('invalid measurement duration')
    output = {'full_seconds': full_seconds}
    for metric in ('completed', 'allowed'):
        one, two = first[metric + '_bins'], second[metric + '_bins']
        bins = [(one[i] if i < len(one) else 0) + (two[i] if i < len(two) else 0)
                for i in range(full_seconds)]
        output[metric] = {'minimum_rps': min(bins), 'maximum_rps': max(bins),
                          'average_rps': round(sum(bins) / full_seconds, 3),
                          'bins': bins, 'excluded_partial_tail': sum(one[full_seconds:]) + sum(two[full_seconds:])}
    return output


def evaluate(first, second, seconds, unavailable, recovered, recovery, rate=RATE_PER_NODE):
    total = first['completed'] + second['completed']
    allowed = first['decisions'].get('allow', 0) + second['decisions'].get('allow', 0)
    duration = max(first['wall_seconds'], second['wall_seconds']) + abs(first['start_offset_seconds'] - second['start_offset_seconds'])
    throughput = round(total / duration, 3) if duration > 0 else 0
    allowed_rate = round(allowed / duration, 3) if duration > 0 else 0
    valid = (all(result['scheduled'] == seconds * rate and result['scheduled'] == result['completed'] and
                 sum(result['decisions'].values()) == result['completed'] and set(result['decisions']) <= {'allow'}
                 for result in (first, second)) and
             duration > 0 and abs(first['start_offset_seconds'] - second['start_offset_seconds']) <= 1 and
             first['p95_seconds'] is not None and second['p95_seconds'] is not None and
             first['p95_seconds'] < 1 and second['p95_seconds'] < 1 and
             unavailable == 'storage_error' and recovered == 'allow' and recovery <= 30)
    return throughput, allowed_rate, valid


def measurement(first, second, seconds, rate, output):
    global LAST_MEASUREMENT
    samples = per_second_stats(first, second)
    sha = os.environ.get('GITHUB_SHA', '')
    run_id = os.environ.get('GITHUB_RUN_ID', '')
    evidence = {'schema': 1, 'duration_requested_seconds': seconds, 'offered_rps': rate * 2,
                'tested_commit': sha if re.fullmatch(r'[0-9a-f]{40}', sha) else None,
                'github_run_id': run_id if re.fullmatch(r'[0-9]{1,20}', run_id) else None,
                'first_runner': first, 'second_runner': second, 'one_second_samples': samples,
                'code_paths': ['tools/two_runner_postgres_load.py', 'tools/two_runner_postgres_e2e.py',
                               'tools/postgres_service_soak.py', 'tools/postgres_wait_sampler.py',
                               'demo/server.py', 'demo/postgres_engine.py'],
                'limitations': ['synthetic traffic; not peak capacity or production evidence',
                                'two application VMs and one database primary via temporary public relay',
                                'one-second buckets aligned approximately using PostgreSQL clock; include idle and drain seconds',
                                'last partial second excluded from per-second summaries',
                                'completed includes denials and errors; allowed counts successful admissions only',
                                'no primary failover, independent database failure domain or safe restore test']}
    LAST_MEASUREMENT = evidence
    if output:
        Path(output).write_text(json.dumps(evidence, indent=2, sort_keys=True) + '\n', encoding='utf-8')
    c, a = samples['completed'], samples['allowed']
    note(f"Combined requests per full second: completed lowest {c['minimum_rps']}, average {c['average_rps']}, peak {c['maximum_rps']}; allowed lowest {a['minimum_rps']}, average {a['average_rps']}, peak {a['maximum_rps']}; full seconds {samples['full_seconds']}; partial-tail completed {c['excluded_partial_tail']}, allowed {a['excluded_partial_tail']}.")
    if evidence['tested_commit']:
        note(f"Tested commit {evidence['tested_commit']}; source paths: tools/two_runner_postgres_load.py, tools/two_runner_postgres_e2e.py, tools/postgres_service_soak.py, tools/postgres_wait_sampler.py, demo/server.py, demo/postgres_engine.py. Bins use approximate runner alignment, include idle and drain, and exclude the final partial second. Peak is not maximum capacity.")
    return evidence


def host_note(label, db=None):
    info = hardware()
    if db is not None:
        info['postgres_server'] = str(db.execute('SHOW server_version').fetchone()[0]); db.commit()
    info = sanitize_hardware(info)
    note(f"{label} runner: {info['cpu_model']}; logical CPUs {info['logical_cpus']}; affinity CPUs {info['affinity_cpus']}; memory {info['memory_kib']} KiB; disk {info['disk_total_bytes']} bytes; {info['os']}; {info['architecture']}; Python {info['python']}; PostgreSQL server {info['postgres_server']}.")
    return info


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
            host = host_note('First', db)
            # Allow the peer's bounded DNS/TLS readiness retry and rendezvous.
            deadline = time.monotonic() + 360
            while time.monotonic() < deadline:
                row = db.execute('SELECT start_at FROM archx_load_control WHERE id=1').fetchone(); db.commit()
                if row[0] is not None: break
                time.sleep(.2)
            else: raise TimeoutError('peer did not start')
            offset = timed_start(db, row[0])
            STAGE = 'first runner workload'
            sampler = WaitSampler(factory)
            sampler.start()
            try:
                result = drive(service_port, args.seconds, 0, offset, args.rate_per_node)
            finally:
                sampler.stop()
            result['runner'] = host
            result['database_wait_samples'] = sampler.snapshot()
            if args.output:
                sha, run_id = os.environ.get('GITHUB_SHA', ''), os.environ.get('GITHUB_RUN_ID', '')
                observed = {'schema': 1, 'completion': 'first_runner_workload_only',
                            'tested_commit': sha if re.fullmatch(r'[0-9a-f]{40}', sha) else None,
                            'github_run_id': run_id if re.fullmatch(r'[0-9]{1,20}', run_id) else None,
                            'first_runner': read_json(json.dumps(result))}
                Path(args.output).write_text(json.dumps(observed, indent=2, sort_keys=True) + '\n', encoding='utf-8')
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
    global STAGE, LAST_MEASUREMENT, CLIENT_DIAGNOSTICS
    STAGE = 'encrypted rendezvous validation'
    contact = json.loads(Path(args.contact).read_text(encoding='utf-8'))
    hostname, password, secret, fingerprint = (contact[k] for k in ('hostname', 'password', 'secret', 'certificate_sha256'))
    if (not re.fullmatch(r'[a-z0-9-]{1,100}\.trycloudflare\.com', hostname) or not re.fullmatch(r'[0-9a-f]{48}', password) or
            not re.fullmatch(r'[0-9a-f]{64}', secret) or not re.fullmatch(r'[0-9a-f]{64}', fingerprint) or
            not hmac.compare_digest(hashlib.sha256(Path(args.cert).read_bytes()).hexdigest(), fingerprint)):
        raise ValueError('invalid rendezvous')
    CLIENT_DIAGNOSTICS = fixture.ClientDiagnostics(hostname)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0)); proxy_port = sock.getsockname()[1]
    proxy = service = db = None
    with tempfile.TemporaryDirectory() as tmp:
        try:
            STAGE = 'second runner relay startup'
            proxy = fixture.start_client(args.binary, hostname, proxy_port, diagnostics=CLIENT_DIAGNOSTICS)
            def factory():
                if proxy is None or proxy.poll() is not None:
                    raise RelayProcessExited('local relay stopped')
                return fixture.connection(proxy_port, password, args.cert)
            host = host_note('Second')
            STAGE = 'verified TLS database connection'
            db = connect_with_retry(factory)
            host['postgres_server'] = str(db.execute('SHOW server_version').fetchone()[0]); db.commit()
            # Fixed-format latency evidence for the tunneled database path:
            # the round trip decides how long the shared guard is held per
            # request, which is what the workload assertions ultimately test.
            probe_rtts = []
            for _ in range(12):
                probe_started = time.monotonic()
                db.execute('SELECT 1').fetchone(); db.commit()
                probe_rtts.append((time.monotonic() - probe_started) * 1000)
            probe_rtts.sort()
            note(f"Database round trips over the relay: min {probe_rtts[0]:.0f} ms, "
                 f"median {probe_rtts[len(probe_rtts) // 2]:.0f} ms, max {probe_rtts[-1]:.0f} ms "
                 f"(12 probes before the workload).")
            host = sanitize_hardware(host)
            STAGE = 'second application server startup'
            service, port = fixture.start_service(proxy_port, password, secret, Path(args.cert), Path(tmp), override=OVERRIDE, sealed=False, trusted_proxy=True)
            start = float(db.execute('SELECT extract(epoch FROM clock_timestamp())').fetchone()[0]) + 20
            db.execute('UPDATE archx_load_control SET start_at=%s WHERE id=1', (start,)); db.commit()
            offset = timed_start(db, start)
            STAGE = 'second runner workload'
            second = drive(port, args.seconds, 1, offset, args.rate_per_node)
            second['runner'] = host
            # Preserve the peer's measured workload even if the source result
            # or recovery check subsequently fails. It is not a combined pass.
            sha = os.environ.get('GITHUB_SHA', '')
            run_id = os.environ.get('GITHUB_RUN_ID', '')
            LAST_MEASUREMENT = {'schema': 1, 'duration_requested_seconds': args.seconds,
                                'offered_rps': args.rate_per_node * 2,
                                'tested_commit': sha if re.fullmatch(r'[0-9a-f]{40}', sha) else None,
                                'github_run_id': run_id if re.fullmatch(r'[0-9]{1,20}', run_id) else None,
                                'second_runner': read_json(json.dumps(second))}
            if args.output:
                Path(args.output).write_text(json.dumps(LAST_MEASUREMENT, indent=2, sort_keys=True) + '\n', encoding='utf-8')
            STAGE = 'waiting for first runner result'
            deadline = time.monotonic() + 180
            while time.monotonic() < deadline:
                row = db.execute('SELECT first_result FROM archx_load_control WHERE id=1').fetchone(); db.commit()
                if row[0]: break
                time.sleep(.5)
            else: raise TimeoutError('first result unavailable')
            first = read_json(row[0]); second = read_json(json.dumps(second))
            evidence = measurement(first, second, args.seconds, args.rate_per_node, args.output)
            STAGE = 'controlled dependency outage and recovery'
            db.close(); db = None
            fixture.stop(proxy); proxy = None
            unavailable = call(port, 1)
            recovered = 'timeout'; recovery_started = time.monotonic()
            proxy = fixture.start_client(args.binary, hostname, proxy_port, diagnostics=CLIENT_DIAGNOSTICS)
            while time.monotonic() - recovery_started < 30:
                recovered = call(port, 2)
                if recovered == 'allow': break
                if recovered not in ('storage_error', 'capacity_exceeded', 'transport_error'): break
                time.sleep(.1)
            recovery = round(time.monotonic() - recovery_started, 3)
            throughput, allowed_rate, valid = evaluate(first, second, args.seconds, unavailable, recovered, recovery, args.rate_per_node)
            evidence.update({'completed_average_rps_including_partial_tail': throughput,
                             'allowed_average_rps_including_partial_tail': allowed_rate,
                             'relay_outage_outcome': unavailable, 'recovery_outcome': recovered,
                             'recovery_seconds': recovery, 'workload_and_recovery_passed': valid,
                             'client_relay_error_categories': CLIENT_DIAGNOSTICS.snapshot()})
            if args.output:
                Path(args.output).write_text(json.dumps(evidence, indent=2, sort_keys=True) + '\n', encoding='utf-8')
            wait_samples = first.get('database_wait_samples')
            if wait_samples:
                note(f"Synthetic DB activity samples {wait_samples['samples']}, sample failures {wait_samples['failures']}, "
                     f"collector stopped {wait_samples['collector_stopped']}; peak active Lock waiters "
                     f"{wait_samples['peaks']['active_lock']}, summed active Lock observations "
                     f"{wait_samples['sums']['active_lock']}. Includes observer/control connections; "
                     'sampling can perturb load and does not identify queries or prove root cause.')
            for label, observed in (('First', first), ('Second', second)):
                counts = observed['decisions']
                note(f"{label} runner: scheduled {observed['scheduled']}, completed {observed['completed']}, p95 {observed['p95_seconds']} s, duration {observed['wall_seconds']} s, start offset {observed['start_offset_seconds']} s; decisions: allow {counts.get('allow', 0)}, rate_limited {counts.get('rate_limited', 0)}, storage_error {counts.get('storage_error', 0)}, capacity_exceeded {counts.get('capacity_exceeded', 0)}, transport_error {counts.get('transport_error', 0)}, unexpected {counts.get('unexpected', 0)}, overload {counts.get('overload', 0)}.")
            categories = evidence['client_relay_error_categories']
            note('Client relay fixed error categories (including startup and injected outage, not a root-cause finding): ' +
                 (', '.join(f'{key}={categories[key]}' for key in sorted(categories)) if categories else 'none observed') + '.')
            note(f"Offered {2 * args.rate_per_node} requests/s across two GitHub-hosted VMs; conservative combined completed {throughput} requests/s and allowed {allowed_rate} requests/s; stopped local relay outcome {unavailable}, recovery {recovered} in {recovery} s.")
            note('Synthetic test with two independent application VMs and one primary over a temporary public Cloudflare relay with verified PostgreSQL TLS. No primary failover, disaster recovery, production traffic, maximum-capacity or provider uptime guarantee is established.')
            note(('Workload and outage assertions passed' if valid else 'Workload or outage assertions failed') + ('; two-hour duration exercised.' if args.seconds >= 7200 else '; short run is not two-hour evidence.'), failure=not valid)
            STAGE = 'peer result notification'
            db = factory()
            db.execute('UPDATE archx_load_control SET second_result=%s WHERE id=1', (json.dumps({'done': True, 'passed': valid}),)); db.commit()
            return 0 if valid else 1
        finally:
            if db: db.close()
            fixture.stop(service); fixture.stop(proxy)
            CLIENT_DIAGNOSTICS.wait()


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


def record_incomplete_peer(output, stage):
    """Persist fixed diagnostics without exception text or contact details.

    If the workload already wrote measurements, retain them. A failed outage
    must not erase earlier observed results or be represented as a pass.
    """
    stages = {'startup', 'encrypted rendezvous validation', 'second runner relay startup',
              'verified TLS database connection', 'second application server startup',
              'second runner workload', 'waiting for first runner result',
              'controlled dependency outage and recovery', 'peer result notification'}
    categories = {'local_relay_process_exited', 'authentication_failed', 'certificate_verification_failed',
                  'tls_not_supported', 'connection_refused', 'connection_timeout', 'connection_closed',
                  'tls_error', 'other_or_unknown'}
    if not output:
        return
    path = Path(output)
    # Never ingest a pre-existing file (which could contain secrets or stale
    # results); preserve only the measurement produced by this process.
    data = dict(LAST_MEASUREMENT) if LAST_MEASUREMENT is not None else {}
    data.update({'schema': 1, 'completion': 'incomplete',
                 'failure_stage': stage if stage in stages else 'unknown',
                 'connection_failure_counts': {k: min(v, 100000) for k, v in CONNECTION_FAILURES.items()
                                               if k in categories and type(v) is int and v > 0}})
    # A failure while reporting back does not erase a completed assertion;
    # before evaluation the outcome is unknown, not an invented failure.
    data.setdefault('workload_and_recovery_passed', None)
    if CLIENT_DIAGNOSTICS is not None:
        data['client_relay_error_categories'] = CLIENT_DIAGNOSTICS.snapshot()
        counts = data['client_relay_error_categories']
        if counts:
            note('Client relay fixed error categories: ' + ', '.join(f'{key}={counts[key]}' for key in sorted(counts)))
        else:
            note('Client relay fixed error categories: none observed.')
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + '\n', encoding='utf-8')


def main():
    p = argparse.ArgumentParser(); sub = p.add_subparsers(dest='command', required=True)
    for cmd in ('source', 'peer', 'await-source'):
        q = sub.add_parser(cmd); q.add_argument('--seconds', type=int, required=True)
        q.add_argument('--rate-per-node', type=float, default=RATE_PER_NODE,
                       help='offered synthetic load per runner (fractional rates allowed); not a production limit')
        if cmd == 'source':
            q.add_argument('--directory', required=True); q.add_argument('--cert', required=True); q.add_argument('--binary', required=True)
            q.add_argument('--output', help='bounded first-runner workload evidence')
        if cmd == 'peer':
            q.add_argument('--contact', required=True); q.add_argument('--cert', required=True); q.add_argument('--binary', required=True)
            q.add_argument('--output', help='bounded synthetic JSON evidence file')
        if cmd == 'await-source': q.add_argument('--result', required=True)
    args = p.parse_args()
    try:
        if (not 1 <= args.seconds <= 7200 or
                not (0 < args.rate_per_node <= 1000) or not math.isfinite(args.rate_per_node) or
                args.seconds * args.rate_per_node > 1000000):
            raise ValueError('invalid bounded synthetic workload')
        if args.command == 'source': return source(args)
        if args.command == 'peer': return peer(args)
        return await_source(args.result, args.seconds)
    except Exception:
        if args.command == 'source':
            try: (Path(args.directory) / 'result').write_text('fail', encoding='ascii')
            except OSError: pass
        if args.command == 'peer':
            try: record_incomplete_peer(args.output, STAGE)
            except OSError: note('Could not save incomplete-run evidence.', failure=True)
        note('The two-runner synthetic run did not complete at ' + STAGE + '; see recorded results for any assertions already evaluated. No failover pass is established. Contact details and error text are withheld.', failure=True)
        return 1


if __name__ == '__main__': raise SystemExit(main())
