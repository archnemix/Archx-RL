#!/usr/bin/env python3
"""Bounded aggregate DB wait sampling for the disposable synthetic load test.

Counts activity states only; it never selects statements, hostnames, addresses,
user names or application data. A sample includes this observer and the test's
control connections. Sampling can perturb a benchmark and is not tracing.
"""
import threading

CATEGORIES = ('active_lock', 'active_client', 'active_io', 'active_other_wait',
              'active_without_wait', 'idle', 'idle_in_transaction', 'other_state')
QUERY = ("SELECT state, wait_event_type, count(*) FROM pg_stat_activity "
         "WHERE datname = current_database() GROUP BY state, wait_event_type")


def summarize(rows):
    result = dict.fromkeys(CATEGORIES, 0)
    for state, wait, count in rows:
        if type(count) is not int or not 0 <= count <= 100000:
            raise ValueError('invalid synthetic sample')
        if state == 'active':
            if wait == 'Lock': category = 'active_lock'
            elif wait == 'Client': category = 'active_client'
            elif wait == 'IO': category = 'active_io'
            elif wait is None: category = 'active_without_wait'
            else: category = 'active_other_wait'
        elif state == 'idle': category = 'idle'
        elif state in ('idle in transaction', 'idle in transaction (aborted)'): category = 'idle_in_transaction'
        else: category = 'other_state'
        result[category] += count
        if result[category] > 100000: raise ValueError('invalid synthetic sample')
    return result


class WaitSampler:
    def __init__(self, factory, interval=1.0):
        self._factory = factory
        self._interval = interval
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._samples = 0
        self._failures = 0
        self._sums = dict.fromkeys(CATEGORIES, 0)
        self._peaks = dict.fromkeys(CATEGORIES, 0)
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._thread.join(timeout=8)

    def snapshot(self):
        with self._lock:
            return {'samples': self._samples, 'failures': self._failures,
                    'sums': dict(self._sums), 'peaks': dict(self._peaks),
                    'collector_stopped': not self._thread.is_alive()}

    def _run(self):
        db = None
        try:
            while not self._stop.is_set():
                try:
                    if db is None: db = self._factory()
                    current = summarize(db.execute(QUERY).fetchall())
                    db.commit()
                    with self._lock:
                        self._samples += 1
                        for key in CATEGORIES:
                            self._sums[key] += current[key]
                            self._peaks[key] = max(self._peaks[key], current[key])
                except Exception:
                    # Fixed failure count only; suppress all database error text.
                    with self._lock: self._failures += 1
                    if db is not None:
                        try: db.close()
                        except Exception: pass
                        db = None
                self._stop.wait(self._interval)
        finally:
            if db is not None:
                try: db.close()
                except Exception: pass


def validate(raw):
    if not isinstance(raw, dict) or set(raw) != {'samples', 'failures', 'sums', 'peaks', 'collector_stopped'}:
        raise ValueError('invalid synthetic wait evidence')
    for key in ('samples', 'failures'):
        if type(raw[key]) is not int or not 0 <= raw[key] <= 8000: raise ValueError('invalid samples')
    if type(raw['collector_stopped']) is not bool: raise ValueError('invalid collector state')
    for group in ('sums', 'peaks'):
        if not isinstance(raw[group], dict) or set(raw[group]) != set(CATEGORIES): raise ValueError('invalid categories')
        if any(type(v) is not int or not 0 <= v <= 800000000 for v in raw[group].values()): raise ValueError('invalid counts')
    if any(raw['peaks'][k] > raw['sums'][k] for k in CATEGORIES): raise ValueError('inconsistent counts')
    return {'samples': raw['samples'], 'failures': raw['failures'], 'sums': dict(raw['sums']),
            'peaks': dict(raw['peaks']), 'collector_stopped': raw['collector_stopped']}
