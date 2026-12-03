#ifndef AX_MACHINE_GUID_WINDOWS_H
#define AX_MACHINE_GUID_WINDOWS_H
#include "platform.h"
#include <windows.h>
/* Testable bounded query of a borrowed key; output only on success. */
ax_signal_status ax_windows_read_guid_key(HKEY key, const wchar_t *name, char out[37]);
ax_signal_status ax_windows_machine_guid(char out[37]);
#endif
