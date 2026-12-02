/* Synthetic values in a disposable current-user registry key; never reads MachineGuid. */
#include "machine_guid_windows.h"
#include <stdio.h>
#include <string.h>
#include <wchar.h>
#define CHECK(x) do { if (!(x)) { fprintf(stderr, "registry fixture failed line %d\n", __LINE__); failed = 1; goto cleanup; } } while (0)
int main(void) {
  wchar_t path[128]; HKEY key = NULL, write_only = NULL; int failed = 0, created = 0; char out[37];
  DWORD disposition = 0;
  swprintf(path, 128, L"Software\\ArchxGuidTest-%lu", (unsigned long)GetCurrentProcessId());
  CHECK(RegCreateKeyExW(HKEY_CURRENT_USER, path, 0, NULL, REG_OPTION_VOLATILE,
                        KEY_QUERY_VALUE | KEY_SET_VALUE, NULL, &key, &disposition) == ERROR_SUCCESS);
  created = disposition == REG_CREATED_NEW_KEY;
  CHECK(created);
  CHECK(RegOpenKeyExW(HKEY_CURRENT_USER, path, 0, KEY_SET_VALUE, &write_only) == ERROR_SUCCESS);
  CHECK(ax_windows_read_guid_key(write_only, L"fixture", out) == AX_SIGNAL_DENIED && out[0] == 0);
  CHECK(ax_windows_read_guid_key(key, L"fixture", out) == AX_SIGNAL_ABSENT);
  const wchar_t good[] = L"00112233-4455-6677-8899-AABBCCDDEEFF";
  CHECK(RegSetValueExW(key, L"fixture", 0, REG_SZ, (const BYTE *)good, sizeof good) == ERROR_SUCCESS);
  CHECK(ax_windows_read_guid_key(key, L"fixture", out) == AX_SIGNAL_AVAILABLE);
  CHECK(strcmp(out, "00112233-4455-6677-8899-aabbccddeeff") == 0);
  CHECK(RegSetValueExW(key, L"fixture", 0, REG_BINARY, (const BYTE *)good, sizeof good) == ERROR_SUCCESS);
  CHECK(ax_windows_read_guid_key(key, L"fixture", out) == AX_SIGNAL_INVALID && out[0] == 0);
  /* RegSetValueExW may add a terminator if one follows the specified data. */
  wchar_t not_terminated[37];
  memcpy(not_terminated, good, sizeof not_terminated);
  not_terminated[36] = L'x';
  CHECK(RegSetValueExW(key, L"fixture", 0, REG_SZ, (const BYTE *)not_terminated, 36 * sizeof(wchar_t)) == ERROR_SUCCESS);
  CHECK(ax_windows_read_guid_key(key, L"fixture", out) == AX_SIGNAL_INVALID && out[0] == 0);
  const wchar_t zero[] = L"00000000-0000-0000-0000-000000000000";
  CHECK(RegSetValueExW(key, L"fixture", 0, REG_SZ, (const BYTE *)zero, sizeof zero) == ERROR_SUCCESS);
  CHECK(ax_windows_read_guid_key(key, L"fixture", out) == AX_SIGNAL_PLACEHOLDER && out[0] == 0);
  const wchar_t oversized[] = L"00112233-4455-6677-8899-aabbccddeeff-extra";
  CHECK(RegSetValueExW(key, L"fixture", 0, REG_SZ, (const BYTE *)oversized, sizeof oversized) == ERROR_SUCCESS);
  CHECK(ax_windows_read_guid_key(key, L"fixture", out) == AX_SIGNAL_INVALID && out[0] == 0);
cleanup:
  if (write_only && RegCloseKey(write_only) != ERROR_SUCCESS) failed = 1;
  if (key && RegCloseKey(key) != ERROR_SUCCESS) failed = 1;
  if (created && RegDeleteKeyW(HKEY_CURRENT_USER, path) != ERROR_SUCCESS) failed = 1;
  if (!failed) puts("synthetic registry query passed");
  return failed;
}
