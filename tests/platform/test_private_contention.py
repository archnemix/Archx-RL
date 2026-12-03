"""Coordinated process contention on synthetic per-user storage; no IDs logged."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

fixture, lock_probe = sys.argv[1:]
COUNT = 8


def wait_for(predicate, processes, stage):
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline:
        if predicate():
            return
        if any(p.poll() is not None for p in processes):
            raise AssertionError('child exited before ' + stage)
        time.sleep(.02)
    raise AssertionError('timed out at ' + stage)


def exercise(kill_holder):
    with tempfile.TemporaryDirectory(prefix='archx-contention-') as tmp:
        root = Path(tmp)
        barrier = root / 'barrier'
        data = root / 'data'
        barrier.mkdir(); data.mkdir()
        base = dict(os.environ, XDG_DATA_HOME=str(data), LOCALAPPDATA=str(data),
                    ARCHX_TEST_BARRIER=str(barrier))
        children = []
        try:
            for i in range(COUNT):
                env = dict(base, ARCHX_TEST_PARTICIPANT=str(i))
                children.append(subprocess.Popen([fixture], env=env, stdout=subprocess.PIPE,
                                                 stderr=subprocess.PIPE))
            wait_for(lambda: all((barrier / f'ready-{i}').is_file() for i in range(COUNT)),
                     children, 'ready')
            (barrier / 'start').touch()
            wait_for(lambda: (barrier / 'holder').is_file() and
                     all((barrier / f'attempt-{i}').is_file() for i in range(COUNT)),
                     children, 'lock contention')
            holder = int((barrier / 'holder').read_text())
            assert 0 <= holder < COUNT
            assert not (data / 'archx' / 'device_id').exists()
            assert subprocess.run([lock_probe, str(data / 'archx' / 'lock')],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  timeout=10).returncode == 0, 'sentinel lock was not held'
            assert all(p.poll() is None for p in children)
            if kill_holder:
                children[holder].kill()
                children[holder].communicate(timeout=10)
                assert children[holder].returncode != 0
            else:
                (barrier / 'release').touch()
            values = []
            for i, process in enumerate(children):
                if kill_holder and i == holder:
                    continue
                stdout, _ = process.communicate(timeout=25)
                assert process.returncode == 0, 'contending client failed'
                value = stdout.strip()
                assert len(value) == 64 and all(c in b'0123456789abcdef' for c in value)
                values.append(value)
            assert len(values) == COUNT - int(kill_holder) and len(set(values)) == 1
            assert (data / 'archx' / 'device_id').read_bytes() == values[0]
        finally:
            for process in children:
                if process.poll() is None:
                    process.kill()
                process.communicate(timeout=10)


exercise(False)
exercise(True)
print('coordinated fallback contention and lock-holder exit passed; synthetic values withheld')
