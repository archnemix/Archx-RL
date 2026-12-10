#!/usr/bin/env python3
"""Disposable two-runner synthetic test over a temporary Cloudflare TCP relay.

All inputs, credentials, certificates and signals are synthetic. The contact
file must be encrypted before upload. Never print provider URLs, nonce values,
SQL errors, credentials, or network addresses. This is not production setup.
"""
import argparse
import hashlib
import hmac
import json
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
sys.path[:0] = [str(ROOT / 'demo'), str(ROOT / 'tests')]
from engine import policy
from postgres_engine import initialize
from signal_validation import synthetic_signal
from test_postgres_engine import http_request

OVERRIDE = {'max_requests': 5, 'ip_max_requests': 100, 'device_max_requests': 5, 'history_seconds': 60}
SETTINGS = policy(override=OVERRIDE)
FIXTURE_BODY = {'signals': {'machine_id': synthetic_signal('machine_id', 'two-runner-e2e')}}
KEY = bytes(range(32))  # public test-only demo encryption key
STAGE = 'startup'


def safe_report(message, failure=False):
    print(f"::{('error' if failure else 'notice')} title=Two-runner synthetic E2E::{message}", flush=True)
    summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if summary:
        with open(summary, 'a', encoding='utf-8') as stream:
            stream.write('## Two-runner synthetic E2E\n\n' + message + '\n')


def secret_file(path, value):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as stream: json.dump(value, stream)


def run_quiet(cmd, *, sql=None):
    subprocess.run(cmd, input=sql, text=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=30)


def connection(port, password, cert):
    import psycopg
    return psycopg.connect(host='localhost', hostaddr='127.0.0.1', port=port, user='archx_two_runner', password=password,
                           dbname='archx_two_runner', sslmode='verify-full', sslrootcert=str(cert), connect_timeout=5)


def start_service(port, password, secret, cert, directory, *, override=None, sealed=True, trusted_proxy=False):
    from psycopg.conninfo import make_conninfo
    config = directory / 'policy.json'
    key = directory / 'sealed-key'
    config.write_text(json.dumps(OVERRIDE if override is None else override), encoding='utf-8')
    if sealed:
        key.write_text(KEY.hex(), encoding='ascii'); key.chmod(0o600)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0)); service_port = sock.getsockname()[1]
    dsn = make_conninfo(host='localhost', hostaddr='127.0.0.1', port=port, user='archx_two_runner', password=password,
                        dbname='archx_two_runner', sslmode='verify-full', sslrootcert=str(cert), connect_timeout=5)
    env = dict(os.environ, ARCHX_POSTGRES_DSN=dsn, ARCHX_DEMO_SECRET=secret)
    command = [sys.executable, str(ROOT / 'demo/server.py'), '--host', '127.0.0.1',
               '--port', str(service_port), '--experimental-postgres', '--config', str(config)]
    if sealed: command += ['--sealed-private-key', str(key)]
    if trusted_proxy:
        command += ['--trusted-proxy', '127.0.0.0/8', '--max-connections', '256',
                    '--connection-rate', '100', '--connection-burst', '256']
    proc = subprocess.Popen(command, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        if proc.poll() is not None: raise RuntimeError('demo service did not start')
        try:
            if http_request(service_port, '/api/v2/config')[0] == 200: return proc, service_port
        except Exception: pass
        time.sleep(.1)
    proc.terminate(); raise RuntimeError('demo service timeout')


def relay_failure_category(log_text):
    """Return only a fixed diagnostic category; never publish relay log text."""
    text = log_text.lower()
    if '429 too many requests' in text or 'status code 429' in text:
        return 'http_429_observed'
    if 'no such host' in text or 'temporary failure in name resolution' in text:
        return 'dns_failure_observed'
    if 'deadline exceeded' in text or 'i/o timeout' in text:
        return 'network_timeout_observed'
    if 'certificate verify failed' in text or 'certificate signed by unknown authority' in text:
        return 'certificate_failure_observed'
    if 'failed to request quick tunnel' in text:
        return 'quick_tunnel_request_failed'
    return 'other_or_unknown'


def quick_tunnel_hostname(log_text):
    """Read the URL from the provisioning success banner, not arbitrary URLs."""
    match = re.search(r'Your (?:protected )?quick Tunnel has been created![\s\S]{0,1024}?'
                      r'https://([a-z0-9-]{1,100}\.trycloudflare\.com)(?![a-z0-9.-])', log_text)
    return match.group(1) if match else None


def start_relay(binary, log_path):
    # Quick Tunnel provisioning can fail transiently. Retry with fresh ephemeral
    # processes, but never echo the log, endpoint, or exception details.
    diagnostics = []
    def save_diagnostics():
        # Only fixed categories and outcomes leave the private relay log.
        latest = diagnostics[-1]
        print('::notice title=Relay startup::Attempt ' + str(len(diagnostics)) + ': ' +
              latest['outcome'] + ', ' + latest.get('category', 'not_applicable') + '.', flush=True)
        try:
            Path(log_path).with_name('relay-diagnostics.json').write_text(
                json.dumps({'schema': 1, 'attempts': diagnostics}, sort_keys=True) + '\n', encoding='utf-8')
        except OSError:
            pass  # Do not change relay lifecycle or expose filesystem errors.
    for attempt in range(2):
        log = open(log_path, 'w', encoding='utf-8')
        proc = subprocess.Popen([binary, 'tunnel', '--no-autoupdate', '--protocol', 'http2', '--url', 'tcp://127.0.0.1:5432'],
                                stdout=log, stderr=subprocess.STDOUT)
        deadline = time.monotonic() + 55
        while time.monotonic() < deadline:
            if proc.poll() is not None: break
            text = Path(log_path).read_text(encoding='utf-8', errors='replace')[-20000:]
            found = quick_tunnel_hostname(text)
            if found:
                diagnostics.append({'outcome': 'hostname_published'})
                save_diagnostics()
                return proc, log, found
            time.sleep(.25)
        text = Path(log_path).read_text(encoding='utf-8', errors='replace')[-20000:]
        diagnostics.append({'outcome': 'process_exited' if proc.poll() is not None else 'hostname_timeout',
                            'category': relay_failure_category(text)})
        save_diagnostics()
        stop(proc); log.close()
        if attempt == 0: time.sleep(1)
    raise RuntimeError('relay unavailable')


def stop(proc):
    if proc is None: return
    if proc.poll() is None:
        proc.terminate()
        try: proc.wait(timeout=5)
        except subprocess.TimeoutExpired: proc.kill(); proc.wait(timeout=5)


def source(args):
    global STAGE
    STAGE = 'source database initialization'
    root = Path(args.directory)
    cert = Path(args.cert)
    password, secret = secrets.token_hex(24), secrets.token_hex(32)
    sql = ("CREATE ROLE archx_two_runner LOGIN PASSWORD '" + password + "';\n"
           "CREATE DATABASE archx_two_runner OWNER archx_two_runner;\n")
    run_quiet(['sudo', '-u', 'postgres', 'psql', '-v', 'ON_ERROR_STOP=1'], sql=sql)
    factory = lambda: connection(5432, password, cert)
    initialize(factory, secret.encode('ascii'), SETTINGS)
    with factory() as db:
        db.execute('CREATE TABLE archx_two_runner_control (id INT PRIMARY KEY, request TEXT, response TEXT)')
        db.execute('INSERT INTO archx_two_runner_control(id) VALUES (1)')
    service = relay = log = None
    try:
        STAGE = 'first application server startup'
        service, service_port = start_service(5432, password, secret, cert, root)
        STAGE = 'temporary relay startup'
        relay, log, host = start_relay(args.binary, root / 'relay.log')
        contact = {'hostname': host, 'password': password, 'secret': secret,
                   'certificate_sha256': hashlib.sha256(cert.read_bytes()).hexdigest()}
        secret_file(root / 'contact.json', contact)
        STAGE = 'first application server command loop'
        deadline = time.monotonic() + 300
        while time.monotonic() < deadline:
            if relay.poll() is not None or service.poll() is not None: raise RuntimeError('source process exited')
            with factory() as db:
                item = db.execute('SELECT request FROM archx_two_runner_control WHERE id=1').fetchone()[0]
                if item:
                    request = json.loads(item)
                    if request.get('operation') == 'done':
                        value = 'ok' if request.get('passed') is True else 'fail'
                        (root / 'result').write_text(value, encoding='ascii')
                        return 0 if value == 'ok' else 1
                    if request.get('operation') != 'check' or not isinstance(request.get('box'), dict):
                        raise ValueError('invalid control operation')
                    code, response = http_request(service_port, '/api/v2/check', request['box'])
                    db.execute('UPDATE archx_two_runner_control SET request=NULL, response=%s WHERE id=1',
                               (json.dumps({'status': code, 'decision': response.get('decision'),
                                            'reason': response.get('reason')}),))
            time.sleep(.05)
        raise TimeoutError('remote runner did not finish')
    finally:
        stop(service); stop(relay)
        if log: log.close()


class ClientDiagnostics:
    """Count fixed categories from private relay stderr; never retain raw text."""
    CATEGORIES = ('websocket_bad_handshake', 'relay_hostname_dns_failure', 'other_dns_failure',
                  'unknown_target_dns_failure', 'network_timeout', 'connection_refused',
                  'certificate_failure', 'origin_connection_failed', 'other_error')

    def __init__(self, relay_hostname=None):
        # The synthetic relay hostname remains in memory only and is never
        # included in a diagnostic, even when it was the failed lookup target.
        self._hostname = relay_hostname.lower() if relay_hostname else None
        self._counts = {category: 0 for category in self.CATEGORIES}
        self._lock = threading.Lock()
        self._threads = []

    def attach(self, stream):
        thread = threading.Thread(target=self.consume, args=(stream,), daemon=True)
        self._threads.append(thread)
        thread.start()

    def wait(self):
        # Call only after stopping every attached relay process.
        for thread in self._threads:
            thread.join(timeout=2)

    def consume(self, stream):
        try:
            while True:
                text = stream.readline(4096)
                if not text: break
                value = text.lower()
                if 'websocket: bad handshake' in value: category = 'websocket_bad_handshake'
                elif 'no such host' in value or 'temporary failure in name resolution' in value:
                    # Go's resolver commonly emits "lookup NAME on ...: no such
                    # host". Match only the lookup target, not an unrelated URL
                    # elsewhere in the same log line. Unknown formats remain
                    # unknown instead of guessing the failing name.
                    found = re.search(r'lookup\s+([a-z0-9.-]+)(?:\s+on\s+[^\s]+)?:\s*(?:no such host|temporary failure in name resolution)', value)
                    if found and self._hostname:
                        category = 'relay_hostname_dns_failure' if found.group(1) == self._hostname else 'other_dns_failure'
                    else:
                        category = 'unknown_target_dns_failure'
                elif 'i/o timeout' in value or 'deadline exceeded' in value: category = 'network_timeout'
                elif 'connection refused' in value: category = 'connection_refused'
                elif 'certificate signed by unknown authority' in value or 'certificate verify failed' in value: category = 'certificate_failure'
                elif 'failed to connect to origin' in value: category = 'origin_connection_failed'
                elif ' err ' in value or ' error=' in value: category = 'other_error'
                else: continue
                with self._lock:
                    self._counts[category] = min(1000000, self._counts[category] + 1)
        except (OSError, ValueError):
            # Relay output is never surfaced, including stream error details.
            pass
        finally:
            try: stream.close()
            except OSError: pass

    def snapshot(self):
        with self._lock:
            return {key: value for key, value in self._counts.items() if value}


def start_client(binary, hostname, port, diagnostics=None):
    proc = subprocess.Popen([binary, 'access', 'tcp', '--hostname', hostname, '--url', '127.0.0.1:' + str(port)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE if diagnostics is not None else subprocess.DEVNULL,
                            text=True, encoding='utf-8', errors='replace')
    if diagnostics is not None:
        diagnostics.attach(proc.stderr)
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline:
        if proc.poll() is not None: break
        try:
            with socket.create_connection(('127.0.0.1', port), timeout=.5): return proc
        except OSError: time.sleep(.1)
    stop(proc); raise RuntimeError('client relay did not start')


def query_remote(db, box):
    with db.cursor() as cur:
        cur.execute('UPDATE archx_two_runner_control SET request=%s, response=NULL WHERE id=1',
                    (json.dumps({'operation': 'check', 'box': box}),))
    db.commit()
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline:
        row = db.execute('SELECT response FROM archx_two_runner_control WHERE id=1').fetchone()
        db.commit()
        if row[0]: return json.loads(row[0])
        time.sleep(.1)
    raise TimeoutError('remote request unavailable')


def new_box(port):
    from nacl.public import PrivateKey
    from sealed_payload import seal
    status, challenge = http_request(port, '/api/v2/challenge')
    if status != 200: raise ValueError('challenge unavailable')
    return seal(dict(FIXTURE_BODY, nonce=challenge['nonce']), bytes(PrivateKey(KEY).public_key))


def peer(args):
    global STAGE
    STAGE = 'encrypted rendezvous validation'
    contact = json.loads(Path(args.contact).read_text(encoding='utf-8'))
    hostname, password, secret, fingerprint = (contact[k] for k in ('hostname', 'password', 'secret', 'certificate_sha256'))
    if (not re.fullmatch(r'[a-z0-9-]{1,100}\.trycloudflare\.com', hostname) or
            not re.fullmatch(r'[0-9a-f]{48}', password) or not re.fullmatch(r'[0-9a-f]{64}', secret) or
            not re.fullmatch(r'[0-9a-f]{64}', fingerprint) or
            not hmac.compare_digest(hashlib.sha256(Path(args.cert).read_bytes()).hexdigest(), fingerprint)):
        raise ValueError('invalid authenticated rendezvous')
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0)); proxy_port = sock.getsockname()[1]
    proxy = service = db = None
    with tempfile.TemporaryDirectory() as temp:
        try:
            STAGE = 'second runner relay startup'
            proxy = start_client(args.binary, hostname, proxy_port)
            factory = lambda: connection(proxy_port, password, args.cert)
            STAGE = 'verified TLS database connection'
            db = factory()
            STAGE = 'second application server startup'
            service, local_port = start_service(proxy_port, password, secret, Path(args.cert), Path(temp))
            STAGE = 'cross-node quota and replay assertions'
            # Each challenge is issued by the second server, then submitted to
            # either local server. The first envelope is replayed across nodes.
            box = new_box(local_port)
            remote = query_remote(db, box)
            if remote.get('decision') != 'allow': raise AssertionError('initial remote request not allowed')
            local_replay = http_request(local_port, '/api/v2/check', box)[1]
            if local_replay.get('reason') != 'replay_rejected': raise AssertionError('cross-node replay not rejected')
            for i in range(4):
                box = new_box(local_port)
                response = query_remote(db, box) if i % 2 == 0 else http_request(local_port, '/api/v2/check', box)[1]
                if response.get('decision') != 'allow': raise AssertionError('expected shared quota allowance')
            denied = http_request(local_port, '/api/v2/check', new_box(local_port))[1]
            if denied.get('decision') != 'rate_limited': raise AssertionError('shared quota was not enforced')
            db.execute('UPDATE archx_two_runner_control SET request=%s WHERE id=1',
                       (json.dumps({'operation': 'done', 'passed': True}),)); db.commit()
            safe_report('Passed: two separate GitHub-hosted jobs ran separate demo servers against one PostgreSQL primary through a temporary Cloudflare relay with verified PostgreSQL TLS. Cross-node sealed replay was rejected and a shared five-request quota was enforced. Synthetic functional test only; not a throughput, independent-primary, partition, failover or disaster-recovery test.')
            return 0
        finally:
            if db: db.close()
            stop(service); stop(proxy)


def await_source(path):
    deadline = time.monotonic() + 320
    while time.monotonic() < deadline:
        try: value = Path(path).read_text(encoding='ascii')
        except OSError: time.sleep(1); continue
        if value == 'ok':
            safe_report('The second runner completed the cross-node quota and replay assertions. This is a synthetic functional test, not a throughput or failover test.')
            return 0
        break
    raise RuntimeError('remote result unavailable')


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest='command', required=True)
    s = sub.add_parser('source'); s.add_argument('--directory', required=True); s.add_argument('--cert', required=True); s.add_argument('--binary', required=True)
    p = sub.add_parser('peer'); p.add_argument('--contact', required=True); p.add_argument('--cert', required=True); p.add_argument('--binary', required=True)
    a = sub.add_parser('await-source'); a.add_argument('--result', required=True)
    args = parser.parse_args()
    try:
        if args.command == 'source': return source(args)
        if args.command == 'peer': return peer(args)
        return await_source(args.result)
    except Exception:
        if args.command == 'source':
            try: (Path(args.directory) / 'result').write_text('fail', encoding='ascii')
            except OSError: pass
        safe_report('The synthetic two-runner test did not complete at ' + STAGE + '. No application, throughput or failover pass is established; contact details and error text are withheld.', failure=True)
        return 1


if __name__ == '__main__': raise SystemExit(main())
