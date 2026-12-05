#!/usr/bin/env python3
"""Synthetic opt-in host event tests; no real identifiers or provider credentials."""
import pathlib
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'demo'))
from engine import Engine, policy
from service import RequestService
from signal_validation import synthetic_signal
from sqlite_engine import SQLiteEngine
from sealed_payload import TransportKeyRing, seal, seal_v3
try:
    from nacl.public import PrivateKey
except ImportError:
    PrivateKey = None

PEER = '192.0.2.44'
SIGNAL = synthetic_signal('machine_id', 'event-test')
BODY = {'signals': {'machine_id': SIGNAL}, 'account': 'synthetic-account'}


class Replay:
    ttl = 300
    def consume(self, nonce, peer):
        return nonce == 'synthetic-nonce' and peer == PEER


class Turnstile:
    sitekey = 'synthetic-sitekey'
    action = 'synthetic-action'
    def verify(self, token):
        return 'valid' if token == 'synthetic-provider-token' else 'invalid'


class EventTests(unittest.TestCase):
    def engine(self):
        return Engine(policy(override={'max_requests': 1000}), secret=b'test-secret')

    def test_invalid_opt_in_and_no_sink_by_default(self):
        engine = self.engine()
        self.assertIsNone(RequestService(engine).event_sink)
        with self.assertRaises(ValueError): RequestService(engine, event_sink='not callable')
        with self.assertRaises(ValueError): RequestService(engine, event_include_raw=True)
        with self.assertRaises(ValueError): RequestService(engine, event_sink=lambda event: None, event_include_raw=1)

    def test_default_event_is_fixed_categories_without_sensitive_data(self):
        events = []
        result = RequestService(self.engine(), event_sink=events.append).check(BODY, PEER)
        self.assertEqual(result['decision'], 'allow')
        self.assertEqual(len(events), 1)
        self.assertEqual(set(events[0]), {'schema', 'decision', 'reason', 'relation'})
        self.assertEqual(events[0]['decision'], 'allow')
        for private in (PEER, SIGNAL, 'synthetic-account'):
            self.assertNotIn(private, repr(events))

    def test_raw_is_explicit_and_is_independent_validated_copy(self):
        events = []
        request = {'signals': {'machine_id': ' ' + SIGNAL.upper() + ' '}, 'account': 'synthetic-account'}
        gate = RequestService(self.engine(), event_sink=events.append, event_include_raw=True)
        result = gate.check(request, '::ffff:192.0.2.44')
        self.assertEqual(result['decision'], 'allow')
        self.assertEqual(events[0]['raw'], {'peer_ip': PEER, 'signals': {'machine_id': SIGNAL}})
        self.assertNotIn('synthetic-account', repr(events))
        events[0]['raw']['signals'].clear()
        self.assertIn('machine_id', request['signals'])

    def test_sealed_body_replay_and_provider_tokens_are_not_exported(self):
        events = []
        gate = RequestService(self.engine(), sealed_key=b'k' * 32, replay=Replay(), turnstile=Turnstile(),
                              event_sink=events.append, event_include_raw=True)
        plaintext = ('{"nonce":"synthetic-nonce","turnstile_token":"synthetic-provider-token",'
                     '"account":"synthetic-account","signals":{"machine_id":"' + SIGNAL + '"}}')
        with patch('service.unseal', return_value=plaintext):
            result = gate.check({'ciphertext': 'synthetic-ciphertext'}, PEER)
        self.assertEqual(result['decision'], 'allow')
        self.assertEqual(events[0]['raw']['signals'], BODY['signals'])
        for secret in ('synthetic-nonce', 'synthetic-provider-token', 'synthetic-account', 'synthetic-ciphertext'):
            self.assertNotIn(secret, repr(events))

    @unittest.skipUnless(PrivateKey, 'install demo/requirements-secure.txt')
    def test_real_sealed_v2_and_v3_exclude_protocol_data(self):
        key = PrivateKey(bytes(range(32)))
        payload = dict(BODY, nonce='synthetic-nonce', turnstile_token='synthetic-provider-token')
        for version in ('v2', 'v3'):
            with self.subTest(version=version):
                events = []
                transport_key = bytes(key) if version == 'v2' else TransportKeyRing({'test': bytes(key)})
                box = (seal(payload, bytes(key.public_key)) if version == 'v2' else
                       seal_v3(payload, 'test', bytes(key.public_key)))
                gate = RequestService(self.engine(), sealed_key=transport_key, replay=Replay(), turnstile=Turnstile(),
                                      event_sink=events.append, event_include_raw=True)
                self.assertEqual(gate.check(box, PEER)['decision'], 'allow')
                self.assertEqual(events[0]['raw'], {'peer_ip': PEER, 'signals': BODY['signals']})
                for secret in ('synthetic-nonce', 'synthetic-provider-token', 'synthetic-account', box['ciphertext']):
                    self.assertNotIn(secret, repr(events))

    def test_invalid_and_precharged_rejections_omit_unvalidated_raw(self):
        events = []
        gate = RequestService(Engine(policy(override={'max_requests': 1})), event_sink=events.append, event_include_raw=True)
        self.assertEqual(gate.check({'signals': {'machine_id': 'bad'}}, PEER)['decision'], 'invalid')
        self.assertEqual(gate.check(BODY, PEER)['decision'], 'rate_limited')
        self.assertEqual([e['decision'] for e in events], ['invalid', 'rate_limited'])
        self.assertTrue(all('raw' not in event for event in events))

    def test_sink_failure_and_mutation_do_not_change_result_or_exception(self):
        def sink(event):
            event.clear()
            raise RuntimeError('synthetic-secret-error')
        gate = RequestService(self.engine(), event_sink=sink, event_include_raw=True)
        self.assertEqual(gate.check(BODY, PEER)['decision'], 'allow')
        with patch.object(gate, '_check', side_effect=RuntimeError('original')):
            with self.assertRaisesRegex(RuntimeError, '^original$'):
                gate.check(BODY, PEER)

    def test_concurrent_events_and_sqlite_backend(self):
        events = []
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / 'state.sqlite'
            gate = RequestService(SQLiteEngine(path, policy(override={'max_requests': 1000}), b's' * 32,
                                                open_mode='create-new'), event_sink=events.append)
            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(lambda _: gate.check(BODY, PEER), range(20)))
        self.assertTrue(all(r['decision'] == 'allow' for r in results))
        self.assertEqual(len(events), 20)
        self.assertTrue(all(event['decision'] == 'allow' for event in events))


if __name__ == '__main__': unittest.main(verbosity=2)
