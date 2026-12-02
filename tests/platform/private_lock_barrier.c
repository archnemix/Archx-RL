/* Test-only process coordination. Never linked into the product libraries. */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#ifdef _WIN32
#include <windows.h>
static void pause_briefly(void) { Sleep(20); }
#else
#include <time.h>
static void pause_briefly(void) { struct timespec ts = {0, 20000000}; (void)nanosleep(&ts, NULL); }
#endif

static int marker_path(char *out, size_t cap, const char *suffix) {
  const char *dir = getenv("ARCHX_TEST_BARRIER");
  if (!dir || !*dir) return -1;
  int n = snprintf(out, cap, "%s/%s", dir, suffix);
  return n < 0 || (size_t)n >= cap ? -1 : 0;
}
static int exists(const char *suffix) {
  char path[2048];
  if (marker_path(path, sizeof path, suffix)) return 0;
  FILE *f = fopen(path, "rb");
  if (!f) return 0;
  return fclose(f) == 0;
}
static int write_marker(const char *suffix, const char *contents) {
  char path[2048];
  if (marker_path(path, sizeof path, suffix)) return -1;
  FILE *f = fopen(path, "wb");
  if (!f) return -1;
  int ok = fputs(contents, f) >= 0;
  if (fclose(f)) ok = 0;
  return ok ? 0 : -1;
}
static int wait_marker(const char *suffix) {
  for (int i = 0; i < 1500; i++) {
    if (exists(suffix)) return 0;
    pause_briefly();
  }
  return -1;
}
static int participant(char suffix[40], const char *prefix) {
  const char *id = getenv("ARCHX_TEST_PARTICIPANT");
  if (!id || !*id || strlen(id) > 2) return -1;
  for (const char *p = id; *p; p++) if (*p < '0' || *p > '9') return -1;
  int n = snprintf(suffix, 40, "%s-%s", prefix, id);
  return n < 0 || n >= 40 ? -1 : 0;
}
int ax_private_test_before_lock(void) {
  char marker[40];
  if (participant(marker, "ready") || write_marker(marker, "ready") || wait_marker("start")) return -1;
  if (participant(marker, "attempt") || write_marker(marker, "attempt")) return -1;
  return 0;
}
int ax_private_test_after_lock(void) {
  /* Only the first process can create this marker while it holds the real lock. */
  if (!exists("holder")) {
    char tmp[40], tmp_path[2048], final_path[2048];
    const char *id = getenv("ARCHX_TEST_PARTICIPANT");
    if (participant(tmp, "holder") || marker_path(tmp_path, sizeof tmp_path, tmp) ||
        marker_path(final_path, sizeof final_path, "holder") || write_marker(tmp, id) ||
        rename(tmp_path, final_path) || wait_marker("release")) return -1;
  }
  return 0;
}
