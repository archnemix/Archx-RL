#include "machine_guid_value.h"
#include "uuid_value.h"
#include <string.h>

ax_signal_status ax_machine_guid_value(const unsigned char *data, size_t size, char out[37]) {
  if (!out) return AX_SIGNAL_INVALID;
  memset(out, 0, 37);
  if (!data || size != 74 || data[72] || data[73]) return AX_SIGNAL_INVALID;
  unsigned char ascii[36] = {0};
  int valid = 1;
  for (size_t i = 0; i < sizeof ascii; i++) {
    if (data[2*i+1] || !data[2*i]) { valid = 0; break; }
    ascii[i] = data[2*i];
  }
  ax_uuid_status status = valid ? ax_uuid_normalize(ascii, sizeof ascii, out) : AX_UUID_INVALID;
  memset(ascii, 0, sizeof ascii);
  if (status == AX_UUID_PRESENT) return AX_SIGNAL_AVAILABLE;
  if (status == AX_UUID_PLACEHOLDER) return AX_SIGNAL_PLACEHOLDER;
  return AX_SIGNAL_INVALID;
}
