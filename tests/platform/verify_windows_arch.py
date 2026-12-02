"""Check Windows process and PE architectures; never inspect device identifiers."""
import ctypes
import struct
import sys
from ctypes import wintypes
from pathlib import Path

if sys.platform != 'win32' or len(sys.argv) < 2:
    raise SystemExit('Windows architecture check: invalid invocation')
expected = {'x64': 0x8664, 'arm64': 0xaa64}.get(sys.argv[1])
if expected is None:
    raise SystemExit('Windows architecture check: invalid architecture')
kernel = ctypes.WinDLL('kernel32', use_last_error=True)
kernel.GetCurrentProcess.restype = wintypes.HANDLE
kernel.IsWow64Process2.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.USHORT),
                                   ctypes.POINTER(wintypes.USHORT))
kernel.IsWow64Process2.restype = wintypes.BOOL
process_machine = wintypes.USHORT()
native_machine = wintypes.USHORT()
if not kernel.IsWow64Process2(kernel.GetCurrentProcess(), ctypes.byref(process_machine),
                              ctypes.byref(native_machine)):
    raise SystemExit('Windows architecture check: OS API failed')
labels = {0xaa64: 'arm64', 0x8664: 'x64', 0x14c: 'x86'}
native_label = labels.get(native_machine.value, 'other')
process_label = labels.get(process_machine.value or native_machine.value, 'other')
print('::notice title=Python architecture::host=' + native_label + '; process=' + process_label)
if native_machine.value != 0xaa64 or (process_machine.value or native_machine.value) != expected:
    raise SystemExit('Windows architecture check: process or VM architecture mismatch')
for filename in sys.argv[2:]:
    with Path(filename).open('rb') as f:
        header = f.read(64)
        if len(header) != 64 or header[:2] != b'MZ':
            raise SystemExit('Windows architecture check: invalid PE header')
        offset = struct.unpack_from('<I', header, 0x3c)[0]
        if offset < 64 or offset > 1024 * 1024:
            raise SystemExit('Windows architecture check: invalid PE offset')
        f.seek(offset)
        signature = f.read(6)
        if len(signature) != 6 or signature[:4] != b'PE\0\0' or struct.unpack_from('<H', signature, 4)[0] != expected:
            raise SystemExit('Windows architecture check: artifact architecture mismatch')
print('Windows 11 ARM VM: expected ' + sys.argv[1] + ' process and artifact architectures verified')
