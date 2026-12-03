/* Validate registry bytes without interpreting untrusted strings as terminated. */
#ifndef AX_MACHINE_GUID_VALUE_H
#define AX_MACHINE_GUID_VALUE_H
#include <stddef.h>
#include "platform.h"
/* Registry data is UTF-16LE. Only one exactly terminated UUID is accepted. */
ax_signal_status ax_machine_guid_value(const unsigned char *data, size_t size, char out[37]);
#endif
