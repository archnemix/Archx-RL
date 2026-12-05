"""Optional, disposable Redis frequent-caller index; never quota authority.

The host supplies an authenticated caller identity and a Redis-compatible client.
No connection, worker, hook, or Redis dependency is enabled automatically.
"""
import hashlib
import hmac
import re
import secrets

_RECORD = r'''
local old = redis.call('GET', KEYS[3])
if old and old ~= ARGV[1] then return redis.error_reply('frequency configuration mismatch') end
local clock = redis.call('TIME')
local now = tonumber(clock[1]) * 1000 + math.floor(tonumber(clock[2]) / 1000)
local window = tonumber(ARGV[2])
local threshold = tonumber(ARGV[3])
local ttl = window + 1000
redis.call('SET', KEYS[3], ARGV[1], 'PX', ttl)
local expired = redis.call('ZRANGEBYSCORE', KEYS[2], '-inf', now, 'LIMIT', 0, 32)
if #expired > 0 then redis.call('ZREM', KEYS[2], unpack(expired)) end
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now - window)
redis.call('ZADD', KEYS[1], now, ARGV[4])
local n = redis.call('ZCARD', KEYS[1])
if n > threshold then redis.call('ZREMRANGEBYRANK', KEYS[1], 0, n - threshold - 1) end
redis.call('PEXPIRE', KEYS[1], ttl)
n = redis.call('ZCARD', KEYS[1])
if n >= threshold then
    local first = redis.call('ZRANGE', KEYS[1], 0, 0, 'WITHSCORES')
    redis.call('ZADD', KEYS[2], tonumber(first[2]) + window, ARGV[5])
else
    redis.call('ZREM', KEYS[2], ARGV[5])
end
redis.call('PEXPIRE', KEYS[2], ttl)
return n >= threshold and 1 or 0
'''

_LIST = r'''
local old = redis.call('GET', KEYS[2])
if old and old ~= ARGV[1] then return redis.error_reply('frequency configuration mismatch') end
local clock = redis.call('TIME')
local now = tonumber(clock[1]) * 1000 + math.floor(tonumber(clock[2]) / 1000)
local expired = redis.call('ZRANGEBYSCORE', KEYS[1], '-inf', now, 'LIMIT', 0, 32)
if #expired > 0 then redis.call('ZREM', KEYS[1], unpack(expired)) end
return redis.call('ZRANGEBYSCORE', KEYS[1], '(' .. now, '+inf', 'LIMIT', 0, tonumber(ARGV[2]))
'''


class RedisFrequencyIndex:
    """Approximate disposable index of host-supplied caller IDs.

    Calls are synchronous; use a host-managed bounded queue/worker with finite
    Redis timeouts, and never depend on this index for enforcement or auditing.
    """
    def __init__(self, client, *, secret, namespace, threshold, window_seconds=18000):
        if not callable(getattr(client, 'eval', None)):
            raise ValueError('Redis client must support eval')
        if type(secret) is not bytes or len(secret) < 32:
            raise ValueError('Frequency secret must be at least 32 bytes')
        if type(namespace) is not str or not re.fullmatch(r'[a-zA-Z0-9_-]{1,32}', namespace):
            raise ValueError('Invalid frequency namespace')
        if type(threshold) is not int or not 2 <= threshold <= 10000:
            raise ValueError('Invalid frequency threshold')
        if type(window_seconds) is not int or not 1 <= window_seconds <= 604800:
            raise ValueError('Invalid frequency window')
        self.client, self.secret = client, secret
        self._prefix = 'archx-frequency:{' + namespace + '}:'
        self._index, self._config = self._prefix + 'hot', self._prefix + 'config'
        self._window_ms, self._threshold = window_seconds * 1000, threshold
        check = hmac.new(secret, b'archx-frequency-settings-v1\0' + namespace.encode('ascii'), hashlib.sha256).hexdigest()
        self._settings = f'1:{window_seconds}:{threshold}:{check}'

    def token(self, identity):
        """Derive a linkable pseudonym; identity must come from the host."""
        if type(identity) is not str or not 1 <= len(identity) <= 512:
            raise ValueError('Invalid host identity')
        try:
            value = identity.encode('utf-8')
        except UnicodeError:
            raise ValueError('Invalid host identity') from None
        if len(value) > 2048:
            raise ValueError('Invalid host identity')
        return hmac.new(self.secret, b'archx-frequency-v1\0' + self._prefix.encode('ascii') + b'\0' + value, hashlib.sha256).hexdigest()

    def record(self, identity):
        """Record one observed request. Result is best-effort, not a decision."""
        return self.record_token(self.token(identity))

    def record_token(self, token):
        """Record a host-derived pseudonym, never an untrusted client token."""
        if type(token) is not str or not re.fullmatch(r'[0-9a-f]{64}', token):
            raise ValueError('Invalid frequency token')
        result = self.client.eval(_RECORD, 3, self._prefix + 'caller:' + token,
                                  self._index, self._config, self._settings,
                                  self._window_ms, self._threshold, secrets.token_hex(16), token)
        if type(result) is not int or result not in (0, 1):
            raise ValueError('Invalid frequency result')
        return bool(result)

    def frequent(self, *, limit=100):
        """Return at most limit opaque, linkable tokens currently above threshold."""
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError('Invalid result limit')
        result = self.client.eval(_LIST, 2, self._index, self._config, self._settings, limit)
        if not isinstance(result, list) or len(result) > limit:
            raise ValueError('Invalid frequency result')
        tokens = []
        for value in result:
            if isinstance(value, bytes):
                try: value = value.decode('ascii')
                except UnicodeError: raise ValueError('Invalid frequency result') from None
            if type(value) is not str or not re.fullmatch(r'[0-9a-f]{64}', value):
                raise ValueError('Invalid frequency result')
            tokens.append(value)
        return tokens
