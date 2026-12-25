#!/usr/bin/env python3
"""Isolated synthetic two-process HTTP/PostgreSQL soak, not deployment proof.

Only run against the disposable fixture selected by test_postgres_engine.connect.
No real endpoints, account names, credentials or user data belong in this test.
"""
import argparse
import collections
from concurrent.futures import ThreadPoolExecutor
import ipaddress
import json
import multiprocessing
import os
from pathlib import Path
import sys
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tests'))
sys.path.insert(0, str(ROOT / 'demo'))
from test_postgres_engine import connect, http_request
from engine import policy
from postgres_engine import PostgresEngine, initialize
from signal_validation import synthetic_signal

SECRET = b'synthetic-service-soak-secret-at-least-32-bytes'
SETTINGS = policy(override={'max_requests': 10000, 'history_seconds': 60})
DEVICES = [synthetic_signal('machine_id', 'soak-' + str(i)) for i in range(4096)]


def node(queue, outage):
    from http.server import ThreadingHTTPServer
    from server import Handler
    def fixture():
        if outage.is_set(): raise ConnectionError('injected synthetic outage')
        return connect()
    http = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    http.engine = PostgresEngine(fixture, SETTINGS, SECRET)
    http.trusted_proxies = [ipaddress.ip_network('127.0.0.0/8')]
    queue.put(http.server_address[1])
    http.serve_forever()


def call(port, index):
    import http.client
    # One shared NAT plus a bounded rotating population of test-net addresses.
    peer = '192.0.2.1' if index % 5 == 0 else '198.51.100.' + str(1 + index % 200)
    body = json.dumps({'signals': {'machine_id': DEVICES[index % len(DEVICES)]}})
    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=10)
    try:
        connection.request('POST', '/api/v2/check', body,
                           {'Content-Type': 'application/json', 'X-Forwarded-For': peer})
        response = connection.getresponse()
        result = json.loads(response.read())
        decision = result.get('decision')
        if response.status == 200 and decision == 'allow': return 'allow'
        if response.status == 429 and decision == 'rate_limited': return 'rate_limited'
        if response.status == 503 and decision in ('storage_error', 'capacity_exceeded'): return decision
        return 'unexpected'
    except Exception:
        return 'transport_error'
    finally:
        connection.close()


def run(seconds, rate):
    if type(seconds) is not int or not 1 <= seconds <= 7200 or type(rate) is not int or not 1 <= rate <= 100:
        raise ValueError('invalid synthetic workload')
    ctx = multiprocessing.get_context('spawn')
    queue, outage = ctx.Queue(), ctx.Event()
    processes = []
    with connect() as db: db.execute('DROP SCHEMA IF EXISTS archx_experimental_v1 CASCADE')
    initialize(connect, SECRET, SETTINGS)
    try:
        for _ in range(2):
            proc = ctx.Process(target=node, args=(queue, outage))
            proc.start(); processes.append(proc)
        ports = [queue.get(timeout=30) for _ in processes]
        counts, latencies = collections.Counter(), []
        completed_bins, allowed_bins, non_allow_bins = [], [], []
        lock, slots = threading.Lock(), threading.BoundedSemaphore(256)
        started = time.monotonic()
        measurement_failures = []
        def operation(i, submitted):
            try:
                result = call(ports[i % 2], i)
                finished = time.monotonic()
                with lock:
                    counts[result] += 1
                    latencies.append(finished - submitted)
                    bucket = int(finished - started)
                    if bucket >= 8000: raise ValueError('workload exceeded measurement bound')
                    while len(completed_bins) <= bucket:
                        completed_bins.append(0); allowed_bins.append(0); non_allow_bins.append(0)
                    completed_bins[bucket] += 1
                    if result == 'allow': allowed_bins[bucket] += 1
                    else: non_allow_bins[bucket] += 1
            finally:
                slots.release()
        with ThreadPoolExecutor(max_workers=64) as pool:
            for i in range(seconds * rate):
                target = started + i / rate
                delay = target - time.monotonic()
                if delay > 0: time.sleep(delay)
                submitted = time.monotonic()
                if not slots.acquire(blocking=False):
                    with lock: counts['overload'] += 1
                else:
                    future = pool.submit(operation, i, submitted)
                    def record_failure(done):
                        if done.exception() is not None:
                            with lock: measurement_failures.append(True)
                    future.add_done_callback(record_failure)
            # Wait until the requested interval has actually elapsed, including
            # the fraction between the last scheduled request and its end.
            remaining = started + seconds - time.monotonic()
            if remaining > 0: time.sleep(remaining)
        if measurement_failures: raise ValueError('workload measurement failed')
        wall = time.monotonic() - started
        latencies.sort()
        p95 = latencies[min(len(latencies)-1, int(len(latencies)*0.95))] if latencies else None
        # Simulated application-to-database connection refusal; this is not a
        # real inter-host partition or primary failover.
        def recover(index):
            start = time.monotonic()
            outcomes = collections.Counter()
            while time.monotonic() - start < 30:
                decision = call(ports[1], index)
                outcomes[decision] += 1
                if decision == 'allow' or decision not in ('storage_error', 'capacity_exceeded'):
                    return decision, time.monotonic() - start, dict(outcomes)
                time.sleep(.05)
            return 'timeout', time.monotonic() - start, dict(outcomes)
        outage.set()
        refused = call(ports[0], 1)
        outage.clear()
        recovery, recovery_seconds, recovery_counts = recover(2)
        # A separate real PostgreSQL row-lock hold tests slow-dependency denial.
        holder = connect()
        try:
            holder.execute('SELECT last_time FROM archx_experimental_v1.guard WHERE id=1 FOR UPDATE')
            slow = call(ports[0], 3)
        finally:
            holder.rollback(); holder.close()
        after_lock, lock_recovery_seconds, lock_recovery_counts = recover(4)
        completed = sum(counts.values()) - counts['overload']
        return {'schema': 1, 'description': 'synthetic HTTP over two local processes and one disposable PostgreSQL primary',
                'requested_seconds': seconds, 'offered_rps': rate,
                'scheduled': seconds * rate, 'completed': completed,
                'wall_seconds': round(wall, 3), 'completed_per_second': round(completed / wall, 3),
                'p95_seconds_including_queue': round(p95, 6) if p95 is not None else None,
                'decisions': dict(counts), 'completed_bins': completed_bins, 'allowed_bins': allowed_bins,
                'non_allow_bins': non_allow_bins,
                'simulated_connection_outage': refused,
                'after_outage': recovery, 'recovery_seconds': round(recovery_seconds, 3),
                'connection_recovery_decisions': recovery_counts,
                'actual_guard_lock_timeout': slow, 'after_lock_release': after_lock,
                'lock_recovery_seconds': round(lock_recovery_seconds, 3), 'lock_recovery_decisions': lock_recovery_counts,
                'limitations': ['two processes on one host, not independent servers or a production deployment',
                                'single primary, no actual network partition, promotion, failover or disaster recovery',
                                'test traffic and keys only; HTTP loopback is not HTTPS or real-provider staging',
                                'synthetic connection refusal and real database row lock are distinct faults']}
    finally:
        outage.clear()
        for proc in processes:
            if proc.is_alive(): proc.terminate()
            proc.join(15)
        queue.close(); queue.join_thread()
        with connect() as db: db.execute('DROP SCHEMA IF EXISTS archx_experimental_v1 CASCADE')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--seconds', type=int, default=10)
    parser.add_argument('--rate', type=int, default=52)
    parser.add_argument('--require-selected-target', action='store_true')
    args = parser.parse_args()
    result = run(args.seconds, args.rate)
    print(json.dumps(result, sort_keys=True))
    decisions = result['decisions']
    ok = (result['scheduled'] == result['completed'] and set(decisions) <= {'allow', 'rate_limited'} and
          result['simulated_connection_outage'] == 'storage_error' and result['after_outage'] == 'allow' and
          result['recovery_seconds'] <= 30 and result['actual_guard_lock_timeout'] == 'storage_error' and
          result['after_lock_release'] == 'allow' and result['lock_recovery_seconds'] <= 30)
    if args.require_selected_target:
        ok = (ok and args.seconds >= 7200 and result['p95_seconds_including_queue'] is not None and
              result['p95_seconds_including_queue'] < 1)
    return 0 if ok else 1


if __name__ == '__main__': sys.exit(main())
