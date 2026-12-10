#!/usr/bin/env python3
"""Isolated synthetic PostgreSQL lock-saturation and recovery test.

Uses two HTTP processes and one disposable database on a single host. It is not
an inter-host partition, failover, production benchmark or admission guarantee.
"""
import collections
from concurrent.futures import ThreadPoolExecutor
import json
import multiprocessing
import time

from postgres_service_soak import SECRET, SETTINGS, call, connect, initialize, node


def run():
    ctx = multiprocessing.get_context('spawn')
    queue, outage = ctx.Queue(), ctx.Event()
    workers = []
    with connect() as db: db.execute('DROP SCHEMA IF EXISTS archx_experimental_v1 CASCADE')
    initialize(connect, SECRET, SETTINGS)
    try:
        for _ in range(2):
            process = ctx.Process(target=node, args=(queue, outage))
            process.start(); workers.append(process)
        ports = [queue.get(timeout=30) for _ in workers]
        holder = connect()
        try:
            holder.execute('SELECT last_time FROM archx_experimental_v1.guard WHERE id=1 FOR UPDATE')
            started = time.monotonic()
            with ThreadPoolExecutor(max_workers=64) as pool:
                results = list(pool.map(lambda i: call(ports[i % 2], i), range(64)))
            saturated_seconds = time.monotonic() - started
        finally:
            holder.rollback(); holder.close()
        counts = dict(collections.Counter(results))
        recovery_start = time.monotonic()
        recovery_counts = collections.Counter()
        while time.monotonic() - recovery_start < 30:
            decision = call(ports[1], 200)
            recovery_counts[decision] += 1
            if decision == 'allow' or decision not in ('storage_error', 'capacity_exceeded'):
                break
            time.sleep(.05)
        recovery = time.monotonic() - recovery_start
        return {'schema': 1, 'description': '64 simultaneous synthetic HTTP calls during a PostgreSQL writer-lock hold',
                'decisions': counts, 'saturated_seconds': round(saturated_seconds, 3),
                'recovery_decisions': dict(recovery_counts), 'recovery_seconds': round(recovery, 3),
                'limitations': ['single host and primary; not a network partition or failover',
                                'transport failures under saturation are counted separately, not treated as successful denials',
                                'does not establish an availability or latency SLA']}
    finally:
        for worker in workers:
            if worker.is_alive(): worker.terminate()
            worker.join(15)
        queue.close(); queue.join_thread()
        with connect() as db: db.execute('DROP SCHEMA IF EXISTS archx_experimental_v1 CASCADE')


if __name__ == '__main__':
    result = run()
    print(json.dumps(result, sort_keys=True))
    counts = result['decisions']
    passed = (sum(counts.values()) == 64 and counts.get('storage_error', 0) > 0 and
              set(counts) <= {'storage_error', 'transport_error'} and
              result['recovery_decisions'].get('allow', 0) == 1 and result['recovery_seconds'] <= 30)
    raise SystemExit(0 if passed else 1)
