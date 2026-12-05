#!/usr/bin/env python3
"""Reproduce a synthetic SQLite busy failure and recovery; never uses real data."""
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'demo'))
from engine import policy
from metrics import ServiceMetrics
from signal_validation import synthetic_signal
from sqlite_engine import SQLiteEngine


def run():
    with tempfile.TemporaryDirectory(prefix='archx-busy-') as directory:
        path = Path(directory) / 'state.sqlite'
        metrics = ServiceMetrics()
        engine = SQLiteEngine(path, policy(), b'synthetic-busy-test-secret-32-bytes!',
                              open_mode='create-new', metrics=metrics, clock=lambda: 1000)
        body = {'signals': {'machine_id': synthetic_signal('machine_id', 'busy-diagnostic')}}
        holder = sqlite3.connect(path, isolation_level=None)
        try:
            holder.execute('BEGIN IMMEDIATE')
            start = time.monotonic()
            denied = engine.check(body, '192.0.2.1')['decision']
            elapsed = time.monotonic() - start
        finally:
            holder.rollback()
            holder.close()
        events = metrics.snapshot()['events']
        categories = {name: events[name] for name in events if name.startswith('sqlite_') and events[name]}
        recovered = engine.check(body, '192.0.2.1')['decision']
        with sqlite3.connect(path) as con:
            counts = [row[0] for row in con.execute('SELECT count FROM windows ORDER BY count')]
        return {'schema': 1, 'scope': 'synthetic local SQLite lock, not an explanation of past errors',
                'blocked_decision': denied, 'blocked_elapsed_seconds': round(elapsed, 3),
                'failure_categories': categories, 'recovered_decision': recovered,
                'quota_counts_after_recovery': counts}


if __name__ == '__main__':
    print(json.dumps(run(), indent=2))
