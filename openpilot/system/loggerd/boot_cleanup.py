"""Release abandoned loggerd markers before the first PV5 recording of a boot."""
import os
import re
import stat
from pathlib import Path

SEGMENT = re.compile(r'(?:[0-9a-f]{8}--[0-9a-f]{10}|[0-9]{4}-[0-9]{2}-[0-9]{2}--[0-9]{2}-[0-9]{2}-[0-9]{2})--[0-9]+')
RECORDING_LOCKS = ('rlog.lock', 'fcamera.hevc.lock', 'ecamera.hevc.lock', 'dcamera.hevc.lock', 'qcamera.ts.lock')
BOOT_MARKER = '.carrot_recording_locks_checked'


def _loggerd_running(proc: Path) -> bool:
  # A version installed mid-boot may be missing the marker while an old
  # manager's logger is still running. Fail closed if procfs cannot be read.
  for process in proc.iterdir():
    if process.name.isdecimal():
      try:
        if (process / 'comm').read_bytes().rstrip(b'\n') == b'loggerd':
          return True
      except FileNotFoundError:
        continue
  return False


def clear_recording_locks(root: str, shm: str, *, proc: Path = Path('/proc')) -> int:
  # A marker records the attempt, including a skipped or partial cleanup.
  # Retrying during the same boot could race a writer started by the manager.
  try:
    (Path(shm) / BOOT_MARKER).touch(exist_ok=False)
  except FileExistsError:
    return 0

  if _loggerd_running(proc):
    return 0

  # Strip the normal Paths.log_root() trailing slash before O_NOFOLLOW.
  # Keep both lookups and removal beneath open directory descriptors.
  directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
  try:
    root_fd = os.open(os.path.normpath(root), directory_flags)
  except (FileNotFoundError, NotADirectoryError):
    return 0

  cleared = 0
  try:
    with os.scandir(root_fd) as segments:
      for segment in segments:
        if not SEGMENT.fullmatch(segment.name):
          continue
        try:
          segment_fd = os.open(segment.name, directory_flags, dir_fd=root_fd)
        except (FileNotFoundError, NotADirectoryError):
          continue
        try:
          for name in RECORDING_LOCKS:
            try:
              info = os.stat(name, dir_fd=segment_fd, follow_symlinks=False)
              if stat.S_ISREG(info.st_mode) and info.st_size == 0 and info.st_nlink == 1:
                os.unlink(name, dir_fd=segment_fd)
                cleared += 1
            except FileNotFoundError:
              continue
        finally:
          os.close(segment_fd)
  finally:
    os.close(root_fd)
  return cleared
