"""Opt-in bounded best-effort Redis frequency worker for trusted hosts.

The queue holds derived pseudonyms only; it does not persist or retry events.
It is never used as an authorization, quota or audit source.
"""
import math
import queue
import threading


class FrequencyWorker:
    def __init__(self, index, *, max_pending):
        if not callable(getattr(index, 'token', None)) or not callable(getattr(index, 'record_token', None)):
            raise ValueError('Invalid frequency index')
        if type(max_pending) is not int or not 1 <= max_pending <= 100000:
            raise ValueError('Invalid frequency queue capacity')
        self._index = index
        self._queue = queue.Queue(maxsize=max_pending)
        self._lock = threading.Lock()
        self._thread = None
        self._closed = False
        self._accepted = self._dropped = self._delivered = self._failed = 0

    def start(self):
        """Start exactly once; do not create a worker until explicitly requested."""
        with self._lock:
            if self._closed or self._thread is not None:
                raise RuntimeError('Frequency worker cannot be started')
            thread = threading.Thread(target=self._run, name='archx-frequency-worker', daemon=True)
            self._thread = thread
            try:
                thread.start()
            except BaseException:
                self._thread = None
                raise

    def offer(self, trusted_identity):
        """Non-blockingly enqueue a pseudonym; False means closed or full.

        The host authenticates and authorizes identities independently. Input
        validation can raise ValueError; no network operation runs in this call.
        """
        token = self._index.token(trusted_identity)
        with self._lock:
            if self._closed or self._thread is None or not self._thread.is_alive():
                self._dropped += 1
                return False
            try:
                self._queue.put_nowait(token)
            except queue.Full:
                self._dropped += 1
                return False
            self._accepted += 1
            return True

    def _run(self):
        while True:
            with self._lock:
                if self._closed and self._queue.empty():
                    return
            try:
                token = self._queue.get(timeout=0.1)
            except queue.Empty:
                continue
            try:
                self._index.record_token(token)
            except Exception:
                # Network errors may be ambiguous after a commit. Do not retry
                # or retain exception details, caller identities, or tokens.
                with self._lock: self._failed += 1
            else:
                with self._lock: self._delivered += 1
            finally:
                self._queue.task_done()

    def snapshot(self):
        """Fixed local counts, not a distributed or durable delivery receipt."""
        with self._lock:
            return {'accepted': self._accepted, 'dropped': self._dropped,
                    'delivered': self._delivered, 'failed': self._failed}

    def close(self, timeout):
        """Stop accepting, drain until timeout, and report whether it stopped.

        In-flight Redis calls cannot be interrupted. A False result means the
        daemon may still run; the host owns client timeouts and shutdown policy.
        """
        if type(timeout) not in (int, float) or not 0 <= timeout <= 600 or not math.isfinite(timeout):
            raise ValueError('Invalid frequency worker timeout')
        with self._lock:
            self._closed = True
            thread = self._thread
        if thread is None:
            return True
        if thread is threading.current_thread():
            raise RuntimeError('Cannot join frequency worker from itself')
        thread.join(timeout)
        return not thread.is_alive() and self._queue.empty()
