/* Synthetic data only: no operating-system identifier is read. */
#include "machine_guid_value.h"
#include <stdio.h>
#include <string.h>
#define CHECK(x) do { if (!(x)) { fprintf(stderr, "machine GUID value test failed line %d\n", __LINE__); return 1; } } while (0)
static void encode(const char *s, unsigned char out[74]) {
  memset(out, 0, 74);
  for (size_t i = 0; i < 36; i++) out[2*i] = (unsigned char)s[i];
}
int main(void) {
  unsigned char data[74]; char out[37];
  encode("00112233-4455-6677-8899-AABBCCDDEEFF", data);
  CHECK(ax_machine_guid_value(data, sizeof data, out) == AX_SIGNAL_AVAILABLE);
  CHECK(strcmp(out, "00112233-4455-6677-8899-aabbccddeeff") == 0);
  CHECK(ax_machine_guid_value(data, 72, out) == AX_SIGNAL_INVALID && out[0] == 0);
  data[5] = 1;
  CHECK(ax_machine_guid_value(data, sizeof data, out) == AX_SIGNAL_INVALID && out[0] == 0);
  data[5] = 0; data[10] = 0;
  CHECK(ax_machine_guid_value(data, sizeof data, out) == AX_SIGNAL_INVALID && out[0] == 0);
  encode("00000000-0000-0000-0000-000000000000", data);
  CHECK(ax_machine_guid_value(data, sizeof data, out) == AX_SIGNAL_PLACEHOLDER && out[0] == 0);
  encode("ffffffff-ffff-ffff-ffff-ffffffffffff", data);
  CHECK(ax_machine_guid_value(data, sizeof data, out) == AX_SIGNAL_PLACEHOLDER && out[0] == 0);
  encode("00112233-4455-6677-8899-aabbccddeeff", data); data[72] = 1;
  CHECK(ax_machine_guid_value(data, sizeof data, out) == AX_SIGNAL_INVALID && out[0] == 0);
  CHECK(ax_machine_guid_value(NULL, 74, out) == AX_SIGNAL_INVALID && out[0] == 0);
  puts("synthetic machine GUID validation passed");
  return 0;
}
