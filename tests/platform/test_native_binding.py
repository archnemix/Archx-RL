"""Native product ABI through Python; no real host data is logged."""
import os
from pathlib import Path
import sys
import tempfile

root = Path(os.environ.get('ARCHX_BINDINGS_ROOT', str(Path(__file__).resolve().parents[2])))
sys.path.insert(0, str(root / 'bindings/python'))
from archx_native import Core, RequiredSignalUnavailable

if os.environ['ARCHX_NATIVE_OS'] == 'macos':
    assert os.geteuid() != 0, 'macOS native test requires a non-root process'

config = {'app_id':'synthetic-native-bindings', 'pepper':'synthetic-pepper',
          'rate_limit': {'capacity':1, 'refill_per_sec':0},
          'match': {'mode':'threshold', 'min_matches':1, 'signals':{'ip':'required'}}}
with tempfile.TemporaryDirectory(prefix='archx-native-binding-') as tmp:
    os.environ['LOCALAPPDATA'] = tmp
    os.environ['XDG_DATA_HOME'] = tmp
    with Core(os.environ['ARCHX_NATIVE_LIB'], config) as core:
        collection = core.collect()
        capability = core.capabilities()
        assert collection['platform'] == os.environ['ARCHX_NATIVE_OS']
        assert capability['platform'] == os.environ['ARCHX_NATIVE_OS']
        if os.environ['ARCHX_NATIVE_OS'] == 'macos' or os.environ.get('ARCHX_MACHINE_GUID_MODE') == 'disabled':
            assert capability['signals']['machine_id']['status'] == 'unsupported'
        if os.environ.get('ARCHX_MACHINE_GUID_MODE') == 'enabled':
            assert capability['signals']['machine_id']['status'] != 'unsupported'
        assert len(core.identify()['device_hash']) == 64
        profile = core.profile('192.0.2.17')
        assert core.compare(profile, profile)['result'] == 'match'
        assert core.check('synthetic')['decision'] == 'allow'
        assert core.check('synthetic')['decision'] == 'rate_limited'
        core.reset('synthetic')
        assert core.check('synthetic')['decision'] == 'allow'
    # Capture only public fixed status labels, never the host UUID, serial,
    # pseudonym, profile or arbitrary error text.
    allowed = {'available', 'absent', 'denied', 'placeholder', 'invalid', 'read_error', 'unsupported', 'unknown'}
    for name in ('machine_id', 'product_uuid', 'board_serial'):
        status = capability['signals'][name]['status']
        assert status in allowed
        selected = {'app_id': 'synthetic-native-bindings', 'pepper': 'synthetic-pepper',
                    'match': {'mode': 'threshold', 'min_matches': 1, 'require_available': True,
                              'signals': {name: 'required'}}}
        with Core(os.environ['ARCHX_NATIVE_LIB'], selected) as selected_core:
            try:
                profile = selected_core.profile()
            except RequiredSignalUnavailable as exc:
                assert 'required signal unavailable: ' + name in str(exc)
                outcome = 'unavailable'
            else:
                assert len(profile['signals'][name]) == 64
                again = selected_core.profile()
                assert profile == again
                outcome = 'available'
                profile = again = None
        print('::notice title=Native signal availability::' + name + '=' + status + '; required-profile=' + outcome)
    ip_config = {'app_id': 'synthetic-native-bindings', 'pepper': 'synthetic-pepper',
                 'match': {'mode': 'threshold', 'min_matches': 1, 'require_available': True,
                           'signals': {'ip': 'required'}}}
    with Core(os.environ['ARCHX_NATIVE_LIB'], ip_config) as ip_core:
        try: ip_core.profile()
        except RequiredSignalUnavailable as exc: assert 'ip (not_provided)' in str(exc)
        else: raise AssertionError('missing required IP should fail')
        assert ip_core.profile('192.0.2.17')['signals']['ip'] is not None
print('native Python binding and ABI exercised; no host identifiers logged')
