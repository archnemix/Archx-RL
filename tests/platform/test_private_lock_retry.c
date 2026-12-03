/* Fault-injection fixture: no real identifiers are printed. */
#include "fallback_private.h"
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <string.h>
#include <sys/file.h>
#include <sys/types.h>
#include <unistd.h>

static int attempts;
static int injected_errno;
static int failures;
static int flock_attempts, flock_failures, flock_errno;
int ax_private_test_open_lock(int dir, int flags, mode_t mode) {
  ++attempts;
  if (attempts <= failures) { errno = injected_errno; return -1; }
  return openat(dir, "lock", flags, mode);
}
int ax_private_test_flock(int fd, int operation) {
  if (operation == LOCK_EX) {
    ++flock_attempts;
    if (flock_attempts <= flock_failures) { errno = flock_errno; return -1; }
  }
  return flock(fd, operation);
}
int main(int argc, char **argv) {
  if (argc != 2) return 2;
  int expected, expected_flock = 0, ok;
  if (!strcmp(argv[1], "transient-enoent")) {
    injected_errno = ENOENT; failures = 3; expected = 4; ok = 1;
  } else if (!strcmp(argv[1], "transient-eintr")) {
    injected_errno = EINTR; failures = 7; expected = 8; ok = 1;
  } else if (!strcmp(argv[1], "persistent-enoent")) {
    injected_errno = ENOENT; failures = 20; expected = 8; ok = 0;
  } else if (!strcmp(argv[1], "permission")) {
    injected_errno = EACCES; failures = 20; expected = 1; ok = 0;
  } else if (!strcmp(argv[1], "flock-transient-eintr")) {
    flock_errno = EINTR; flock_failures = 7; expected = 1; expected_flock = 8; ok = 1;
  } else if (!strcmp(argv[1], "flock-persistent-eintr")) {
    flock_errno = EINTR; flock_failures = 20; expected = 1; expected_flock = 8; ok = 0;
  } else if (!strcmp(argv[1], "flock-error")) {
    flock_errno = EIO; flock_failures = 20; expected = 1; expected_flock = 1; ok = 0;
  } else return 2;
  char output[65];
  memset(output, 'X', sizeof output);
  int rc = ax_private_fallback_id(output, sizeof output);
  if (!expected_flock && ok) expected_flock = 1;
  if (attempts != expected || flock_attempts != expected_flock || (rc == 0) != ok || (!ok && output[0] != 'X')) return 1;
  puts("synthetic lock retry check passed");
  return 0;
}
