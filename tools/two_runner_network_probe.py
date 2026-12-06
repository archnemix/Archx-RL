#!/usr/bin/env python3
"""Synthetic two-runner private-network prerequisite, not an end-to-end test.

The ephemeral listener accepts one random test token only. The contact file must
be encrypted before upload and must never be printed. No user data is used.
"""
import argparse
import hmac
import ipaddress
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import time


def addresses():
    output = subprocess.run(['ip', '-json', '-4', 'address', 'show'], capture_output=True,
                            check=True, text=True, timeout=5)
    interfaces = json.loads(output.stdout)
    found = []
    for interface in interfaces:
        name = interface.get('ifname', '')
        if not (name.startswith(('eth', 'en', 'ens')) and 'UP' in interface.get('flags', [])):
            continue
        for item in interface.get('addr_info', []):
            try:
                value = ipaddress.IPv4Address(item.get('local', ''))
            except ipaddress.AddressValueError:
                continue
            if value.is_private and not (value.is_loopback or value.is_link_local):
                found.append(str(value))
    return list(dict.fromkeys(found))[:4]


def report(message, *, failure=False):
    level = 'error' if failure else 'notice'
    print(f'::{level} title=Two-runner network prerequisite::{message}', flush=True)
    summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if summary:
        with open(summary, 'a', encoding='utf-8') as stream:
            stream.write('## Two-runner network prerequisite\n\n' + message + '\n')


def listener(contact, result, timeout):
    ips = addresses()
    if not ips:
        report('No eligible private IPv4 address was available; no multi-server test ran.', failure=True)
        return 1
    token = secrets.token_hex(24)
    with socket.socket() as server:
        server.bind(('0.0.0.0', 0))
        server.listen(4)
        server.settimeout(1)
        fd = os.open(contact, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump({'addresses': ips, 'port': server.getsockname()[1], 'token': token}, stream)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                connection, _ = server.accept()
            except socket.timeout:
                continue
            with connection:
                connection.settimeout(2)
                try:
                    request = connection.recv(256).decode('ascii')
                    if hmac.compare_digest(request, token):
                        connection.sendall(b'authenticated synthetic probe ok')
                        Path(result).write_text('ok', encoding='ascii')
                        return 0
                except (OSError, UnicodeError):
                    continue
    Path(result).write_text('timeout', encoding='ascii')
    return 1


def probe(contact):
    try:
        raw = Path(contact).read_text(encoding='utf-8')
        if len(raw) > 512:
            raise ValueError('invalid contact')
        data = json.loads(raw)
        addrs, port, token = data['addresses'], data['port'], data['token']
        if (not isinstance(addrs, list) or not 1 <= len(addrs) <= 4 or type(port) is not int or
                not 1024 <= port <= 65535 or type(token) is not str or len(token) != 48 or
                any(c not in '0123456789abcdef' for c in token)):
            raise ValueError('invalid contact')
        for addr in addrs:
            address = ipaddress.IPv4Address(addr)
            if not address.is_private or address.is_loopback or address.is_link_local:
                raise ValueError('invalid address')
            try:
                with socket.create_connection((str(address), port), timeout=3) as connection:
                    connection.settimeout(3)
                    connection.sendall(token.encode('ascii'))
                    if connection.recv(64) == b'authenticated synthetic probe ok':
                        report('Authenticated TCP connectivity between two separate GitHub-hosted runner jobs succeeded. This network probe alone is not an application or failover test.')
                        return 0
            except OSError:
                continue
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        report('The encrypted rendezvous or private network probe failed; no multi-server end-to-end test ran.', failure=True)
        return 1
    report('The second GitHub-hosted runner could not reach the first runner over its private network; no multi-server end-to-end test ran.', failure=True)
    return 1


def await_result(path, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            value = Path(path).read_text(encoding='ascii')
        except OSError:
            time.sleep(1)
            continue
        if value == 'ok':
            report('Authenticated TCP connectivity between two separate GitHub-hosted runner jobs succeeded. This network probe alone is not an application or failover test.')
            return 0
        break
    report('The listener did not receive an authenticated connection in time; no multi-server end-to-end test ran.', failure=True)
    return 1


def main():
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest='cmd', required=True)
    a = sub.add_parser('listen'); a.add_argument('--contact', required=True); a.add_argument('--result', required=True)
    b = sub.add_parser('probe'); b.add_argument('--contact', required=True)
    c = sub.add_parser('await-result'); c.add_argument('--result', required=True)
    args = p.parse_args()
    try:
        if args.cmd == 'listen': return listener(args.contact, args.result, 180)
        if args.cmd == 'probe': return probe(args.contact)
        return await_result(args.result, 190)
    except Exception:
        # Do not expose addresses, connection details or exception text.
        report('The synthetic two-runner network prerequisite failed; no multi-server end-to-end test ran.', failure=True)
        return 1


if __name__ == '__main__': raise SystemExit(main())
