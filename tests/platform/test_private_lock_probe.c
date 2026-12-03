/* Attempt the actual private sentinel lock without waiting; print no paths. */
#ifdef _WIN32
#include <windows.h>
int main(int argc, char **argv) {
  if (argc != 2) return 2;
  HANDLE lock = CreateFileA(argv[1], GENERIC_READ | GENERIC_WRITE,
                            FILE_SHARE_READ | FILE_SHARE_WRITE, NULL, OPEN_EXISTING,
                            FILE_ATTRIBUTE_NORMAL | FILE_FLAG_OPEN_REPARSE_POINT, NULL);
  if (lock == INVALID_HANDLE_VALUE) return 2;
  OVERLAPPED overlap = {0};
  BOOL acquired = LockFileEx(lock, LOCKFILE_EXCLUSIVE_LOCK | LOCKFILE_FAIL_IMMEDIATELY, 0, 1, 0, &overlap);
  DWORD error = acquired ? ERROR_SUCCESS : GetLastError();
  if (acquired) (void)UnlockFileEx(lock, 0, 1, 0, &overlap);
  if (!CloseHandle(lock)) return 2;
  return !acquired && error == ERROR_LOCK_VIOLATION ? 0 : 1;
}
#else
#include <errno.h>
#include <fcntl.h>
#include <sys/file.h>
#include <unistd.h>
int main(int argc, char **argv) {
  if (argc != 2) return 2;
  int fd = open(argv[1], O_RDWR | O_NOFOLLOW);
  if (fd < 0) return 2;
  int result = flock(fd, LOCK_EX | LOCK_NB);
  int error = errno;
  if (!result) (void)flock(fd, LOCK_UN);
  if (close(fd)) return 2;
  return result && (error == EWOULDBLOCK || error == EAGAIN) ? 0 : 1;
}
#endif
