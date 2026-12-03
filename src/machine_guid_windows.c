/* Optional registry installation identifier; never write or elevate. */
#include "machine_guid_windows.h"
#include "machine_guid_value.h"
#include <string.h>

static ax_signal_status error_status(LSTATUS status) {
  if (status == ERROR_FILE_NOT_FOUND || status == ERROR_PATH_NOT_FOUND) return AX_SIGNAL_ABSENT;
  if (status == ERROR_ACCESS_DENIED) return AX_SIGNAL_DENIED;
  if (status == ERROR_MORE_DATA) return AX_SIGNAL_INVALID;
  return AX_SIGNAL_READ_ERROR;
}

ax_signal_status ax_windows_read_guid_key(HKEY key, const wchar_t *name, char out[37]) {
  if (!out) return AX_SIGNAL_INVALID;
  memset(out, 0, 37);
  if (!key || !name) return AX_SIGNAL_INVALID;
  unsigned char data[74] = {0};
  DWORD type = 0, bytes = sizeof data;
  LSTATUS rc = RegQueryValueExW(key, name, NULL, &type, data, &bytes);
  ax_signal_status status;
  if (rc != ERROR_SUCCESS) status = error_status(rc);
  else if (type != REG_SZ) status = AX_SIGNAL_INVALID;
  else status = ax_machine_guid_value(data, bytes, out);
  SecureZeroMemory(data, sizeof data);
  return status;
}

ax_signal_status ax_windows_machine_guid(char out[37]) {
  if (!out) return AX_SIGNAL_INVALID;
  memset(out, 0, 37);
  HKEY key = NULL;
  LSTATUS rc = RegOpenKeyExW(HKEY_LOCAL_MACHINE, L"SOFTWARE\\Microsoft\\Cryptography", 0,
                             KEY_QUERY_VALUE | KEY_WOW64_64KEY, &key);
  if (rc != ERROR_SUCCESS) return error_status(rc);
  ax_signal_status status = ax_windows_read_guid_key(key, L"MachineGuid", out);
  if (RegCloseKey(key) != ERROR_SUCCESS) {
    SecureZeroMemory(out, 37);
    return AX_SIGNAL_READ_ERROR;
  }
  return status;
}
