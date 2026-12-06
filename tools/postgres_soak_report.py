#!/usr/bin/env python3
"""Publish bounded, non-sensitive synthetic soak evidence; never copy raw logs."""
import argparse
import json
import math
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys

_DECISIONS = ('allow', 'rate_limited', 'storage_error', 'capacity_exceeded', 'unexpected', 'transport_error', 'overload')
_OUTCOMES = ('allow', 'rate_limited', 'storage_error', 'capacity_exceeded', 'unexpected', 'transport_error', 'timeout')


def number(value, *, minimum=0, maximum=1e10, integer=False):
    if type(value) not in ((int,) if integer else (int, float)) or not math.isfinite(value) or not minimum <= value <= maximum:
        raise ValueError('Invalid numeric result')
    return value


def read_json(path):
    path = Path(path)
    if path.stat().st_size > 65536:
        raise ValueError('Result too large')
    value = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(value, dict):
        raise ValueError('Invalid result')
    return value


def clean_string(value):
    # This is a processor model or software version, never a machine identifier.
    if type(value) is not str or not value or len(value) > 120 or not re.fullmatch(r'[A-Za-z0-9 ,.@()+_:/-]+', value):
        return 'unavailable'
    return value


def hardware():
    cpu = 'unavailable'
    try:
        for line in Path('/proc/cpuinfo').read_text(encoding='ascii').splitlines():
            if line.startswith('model name'):
                cpu = clean_string(line.split(':', 1)[1].strip())
                break
    except (OSError, UnicodeError, IndexError):
        pass
    memory_kib = None
    try:
        for line in Path('/proc/meminfo').read_text(encoding='ascii').splitlines():
            match = re.fullmatch(r'MemTotal:\s+(\d+) kB', line)
            if match:
                memory_kib = number(int(match.group(1)), minimum=1, maximum=1e12, integer=True)
                break
    except (OSError, UnicodeError):
        pass
    os_name = 'unavailable'
    try:
        release = platform.freedesktop_os_release()
        os_name = clean_string(release.get('PRETTY_NAME', ''))
    except OSError:
        pass
    try:
        postgres = clean_string(subprocess.run(['pg_config', '--version'], check=True, text=True,
                                              capture_output=True, timeout=5).stdout.strip())
    except (OSError, subprocess.SubprocessError):
        postgres = 'unavailable'
    server = 'unavailable'
    if os.environ.get('ARCHX_ENABLE_POSTGRES_ENGINE') == '1':
        try:
            sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tests'))
            from test_postgres_engine import connect
            with connect() as db:
                server = clean_string(db.execute('SHOW server_version').fetchone()[0])
        except Exception:
            pass  # Keep connection details and exception text out of evidence.
    try:
        affinity = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        affinity = None
    return {'cpu_model': cpu, 'logical_cpus': os.cpu_count(), 'affinity_cpus': affinity,
            'memory_kib': memory_kib, 'disk_total_bytes': shutil.disk_usage('.').total,
            'os': os_name, 'architecture': clean_string(platform.machine()),
            'python': clean_string(platform.python_version()), 'postgres_client': postgres,
            'postgres_server': server}


def sanitize_result(raw):
    ints = ('requested_seconds', 'offered_rps', 'scheduled', 'completed')
    floats = ('wall_seconds', 'completed_per_second', 'p95_seconds_including_queue', 'recovery_seconds', 'lock_recovery_seconds')
    result = {k: number(raw[k], integer=True) for k in ints}
    result.update({k: number(raw[k]) for k in floats})
    if not isinstance(raw['decisions'], dict) or not set(raw['decisions']).issubset(_DECISIONS):
        raise ValueError('Invalid decision categories')
    result['decisions'] = {k: number(v, integer=True) for k, v in raw['decisions'].items()}
    for k in ('simulated_connection_outage', 'after_outage', 'actual_guard_lock_timeout', 'after_lock_release'):
        if raw[k] not in _OUTCOMES:
            raise ValueError('Invalid outcome')
        result[k] = raw[k]
    r = result
    r['selected_target_met'] = bool(
        r['requested_seconds'] >= 7200 and r['scheduled'] == r['completed'] and
        set(r['decisions']) <= {'allow', 'rate_limited'} and
        sum(r['decisions'].values()) == r['completed'] and r['completed_per_second'] >= 50 and
        r['wall_seconds'] > 0 and r['decisions'].get('allow', 0) / r['wall_seconds'] >= 50 and
        r['p95_seconds_including_queue'] < 1 and
        r['simulated_connection_outage'] == 'storage_error' and r['after_outage'] == 'allow' and
        r['recovery_seconds'] <= 30 and r['actual_guard_lock_timeout'] == 'storage_error' and
        r['after_lock_release'] == 'allow' and r['lock_recovery_seconds'] <= 30)
    return result


def sanitize_hardware(raw):
    text = ('cpu_model', 'os', 'architecture', 'python', 'postgres_client', 'postgres_server')
    counts = ('logical_cpus', 'affinity_cpus', 'memory_kib', 'disk_total_bytes')
    out = {k: clean_string(raw.get(k)) for k in text}
    for k in counts:
        value = raw.get(k)
        out[k] = None if value is None else number(value, integer=True, maximum=1e15)
    return out


def publish(result, host):
    r = result
    lines = [
        'Synthetic PostgreSQL HTTP soak: ' + ('selected target met' if r['selected_target_met'] else 'selected target NOT established'),
        f"Duration {r['wall_seconds']} s; scheduled {r['scheduled']}; completed {r['completed']}; allow {r['decisions'].get('allow', 0)}; rate-limited {r['decisions'].get('rate_limited', 0)}.",
        f"Offered {r['offered_rps']} requests/s; completed {r['completed_per_second']} requests/s; p95 including queue {r['p95_seconds_including_queue']} s.",
        f"Simulated connection refusal {r['simulated_connection_outage']}, recovery {r['after_outage']} in {r['recovery_seconds']} s; held guard lock {r['actual_guard_lock_timeout']}, recovery {r['after_lock_release']} in {r['lock_recovery_seconds']} s.",
        'Measured offered load, not maximum capacity. Two HTTP processes and one PostgreSQL primary share one host; no real multi-host failover, TLS, production traffic or external outage is tested.',
    ]
    if host:
        lines.append(f"Runner: {host['cpu_model']}; logical CPUs {host['logical_cpus']}; affinity CPUs {host['affinity_cpus']}; memory {host['memory_kib']} KiB; disk total {host['disk_total_bytes']} bytes; {host['os']}; {host['architecture']}; Python {host['python']}; PostgreSQL server {host['postgres_server']}; {host['postgres_client']} client tools.")
    else:
        lines.append('Actual runner CPU, memory and disk were not recorded in this run.')
    for line in lines:
        print('::notice title=Synthetic soak evidence::' + line.replace('%', '%25').replace('\r', '%0D').replace('\n', '%0A'))
    summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if summary:
        with open(summary, 'a', encoding='utf-8') as stream:
            stream.write('## Synthetic PostgreSQL soak evidence\n\n' + '\n\n'.join(lines) + '\n')


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--capture-hardware', metavar='PATH')
    p.add_argument('--result')
    p.add_argument('--hardware')
    p.add_argument('--output')
    args = p.parse_args()
    try:
        if args.capture_hardware:
            if args.result or args.hardware or args.output:
                raise ValueError('Invalid arguments')
            Path(args.capture_hardware).write_text(json.dumps(hardware(), sort_keys=True) + '\n', encoding='utf-8')
        else:
            if not args.result or not args.output:
                raise ValueError('Invalid arguments')
            result = sanitize_result(read_json(args.result))
            host = sanitize_hardware(read_json(args.hardware)) if args.hardware else None
            Path(args.output).write_text(json.dumps({'result': result, 'runner': host}, indent=2, sort_keys=True) + '\n', encoding='utf-8')
            publish(result, host)
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        print('::error title=Synthetic soak evidence::Unable to read or validate bounded synthetic evidence.')
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
