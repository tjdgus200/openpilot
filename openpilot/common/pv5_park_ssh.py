"""Local preference and public readiness of the qualified Park SSH guard."""

import os
from pathlib import Path
import stat

PARAM = 'PV5ParkAutoSsh'
PREFERENCE = Path('/data/params/d') / PARAM
MARKER_NAME = 'park-auto-qualified'
MARKER = Path('/run/pv5-conditional-remote') / MARKER_NAME
PARK_MARKER = Path('/run/pv5-park-remote') / MARKER_NAME
# This boot-local receipt is only for saving the preference. The SSH guard
# creates its own qualification marker and never consumes this one.
REGISTRATION_MARKER = Path('/run/pv5-park-registered')


class QualificationRequired(ValueError):
  """No verified local Park enrollment is available for the preference."""


def requested(path=PREFERENCE):
  # The guard runs as root. An unexpected param entry must neither block the
  # watchdog nor make it follow a symlink to another file.
  try:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
      return stat.S_ISREG(os.fstat(fd).st_mode) and os.read(fd, 2) == b'1'
    finally:
      os.close(fd)
  except (AttributeError, OSError):
    return False


def qualified(marker=None):
  if marker is None:
    return _trusted_marker(MARKER) or _trusted_marker(PARK_MARKER)
  return _trusted_marker(marker)


def registered():
  return _trusted_marker(REGISTRATION_MARKER)


def _trusted_marker(marker):
  try:
    root = marker.parent.lstat()
    entry = marker.lstat()
    return (stat.S_ISDIR(root.st_mode) and stat.S_ISREG(entry.st_mode)
            and root.st_uid == entry.st_uid == 0 and entry.st_nlink == 1
            and not (root.st_mode | entry.st_mode) & 0o022 and entry.st_size == 0)
  except OSError:
    return False


WAKE_PATH = '/run/pv5-park-registration-wake'
MAX_WINDOW_NS = 900_000_000_000


def registration_deadline(now_boot_ns, path=WAKE_PATH):
  """Read a root-owned regular 0644 ASCII deadline; reject links and special files."""
  if not hasattr(os, 'O_NOFOLLOW'):
    return None
  fd = None
  try:
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | getattr(os, 'O_CLOEXEC', 0))
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o644
        or info.st_size > 32):
      return None
    raw = os.read(fd, 33)
    if len(raw) != info.st_size or not raw:
      return None
    if raw.endswith(b'\n'):
      raw = raw[:-1]
    if not raw or any(byte < 48 or byte > 57 for byte in raw):
      return None
    deadline = int(raw)
    return deadline if 0 < deadline - now_boot_ns <= MAX_WINDOW_NS else None
  except (OSError, ValueError, OverflowError):
    return None
  finally:
    if fd is not None:
      os.close(fd)
