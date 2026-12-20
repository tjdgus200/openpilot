"""Private tmpfs lease for Park View networking. Manager is the sole writer."""
import os
from pathlib import Path
import stat
import struct
import time


_LEASE_DIR = Path('/dev/shm/openpilot-park-view')
_LEASE_NAME = 'admission.lease'
_PAYLOAD = struct.Struct('!QQ')
_MAX_LEASE_NS = 1_500_000_000


def _open_private_dir(create=False):
  if not hasattr(os, 'getuid') or not hasattr(os, 'O_NOFOLLOW'):
    raise OSError('private Park View runtime directory requires POSIX')
  if create:
    try:
      _LEASE_DIR.mkdir(mode=0o700)
    except FileExistsError:
      pass
  fd = os.open(_LEASE_DIR, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
  try:
    info = os.fstat(fd)
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
      raise PermissionError('Park View runtime directory must be owner-only')
  except OSError:
    os.close(fd)
    raise
  return fd


def park_view_connection_allowed(now_ns: int | None = None, boot_ns: int | None = None) -> bool:
  """Read a complete and current manager snapshot. Missing or damaged leases deny access."""
  try:
    directory = _open_private_dir()
    try:
      fd = os.open(_LEASE_NAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
      try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size != _PAYLOAD.size):
          return False
        deadline = _PAYLOAD.unpack(os.read(fd, _PAYLOAD.size))
      finally:
        os.close(fd)
    finally:
      os.close(directory)
  except (OSError, struct.error):
    return False
  return _current(deadline, now_ns, boot_ns)


def _current(deadline, now_ns, boot_ns):
  if now_ns is None:
    now_ns = time.monotonic_ns()
  if boot_ns is None:
    boot_ns = time.clock_gettime_ns(time.CLOCK_BOOTTIME) if hasattr(time, 'CLOCK_BOOTTIME') else now_ns
  return (0 < deadline[0] - now_ns <= _MAX_LEASE_NS
          and 0 < deadline[1] - boot_ns <= _MAX_LEASE_NS)


class ParkViewAdmissionLease:
  def __init__(self):
    self.deadline = None
    self._witness = None
    self._temporary = f'.admission-{os.getpid()}'

  def publish(self, deadline: tuple[int, int], now_ns: int | None = None, boot_ns: int | None = None) -> bool:
    # Rechecking an unchanged witness after suspend must not extend its lease.
    if self._witness is not None and deadline[0] == self._witness[0]:
      deadline = deadline[0], min(deadline[1], self._witness[1])
    if not _current(deadline, now_ns, boot_ns):
      return False
    self._witness = deadline
    if deadline == self.deadline:
      return True
    try:
      directory = _open_private_dir(create=True)
      try:
        self._unlink(directory, self._temporary)
        fd = os.open(self._temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
        try:
          payload = _PAYLOAD.pack(*deadline)
          if os.write(fd, payload) != len(payload):
            return False
        finally:
          os.close(fd)
        os.replace(self._temporary, _LEASE_NAME, src_dir_fd=directory, dst_dir_fd=directory)
      finally:
        try:
          self._unlink(directory, self._temporary)
        finally:
          os.close(directory)
    except (OSError, struct.error):
      return False
    self.deadline = deadline
    return True

  def revoke(self) -> None:
    self.deadline = None
    try:
      directory = _open_private_dir()
      try:
        self._unlink(directory, _LEASE_NAME)
        self._unlink(directory, self._temporary)
      finally:
        os.close(directory)
    except OSError:
      pass  # Manager still revokes its child and the old snapshot expires.

  @staticmethod
  def _unlink(directory, filename):
    try:
      os.unlink(filename, dir_fd=directory)
    except FileNotFoundError:
      pass
