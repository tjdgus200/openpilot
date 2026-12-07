"""The locally provisioned PV5 basemap and its bounded byte-range source."""
import os
import stat
from functools import lru_cache
from pathlib import Path

from openpilot.selfdrive.navigation.pmtiles import PMTiles

PV5_BASEMAP_PATH = Path('/data/navigation/pv5-basemap.pmtiles')
MAX_CAR_PARAMS_BYTES = 1024 * 1024
MAX_RANGE_BYTES = 4 * 1024 * 1024
MAX_DECODED_BYTES = 8 * 1024 * 1024
UNREADABLE_REVISION = ()


def is_pv5(raw):
  return isinstance(raw, bytes) and 16 <= len(raw) <= MAX_CAR_PARAMS_BYTES and len(raw) % 8 == 0 and _is_pv5(raw)


@lru_cache(maxsize=1)
def _is_pv5(raw):
  from capnp import KjException
  from openpilot.cereal import car

  try:
    with car.CarParams.from_bytes(raw, traversal_limit_in_words=MAX_CAR_PARAMS_BYTES // 8) as cp:
      return cp.brand == 'hyundai' and cp.carFingerprint == 'KIA_PV5' and not cp.notCar
  except (KjException, ValueError):
    return False


def _revision(info):
  # Windows reports different ctime semantics for path and descriptor stats.
  change_time_ns = getattr(info, 'st_birthtime_ns', None) if os.name == 'nt' else info.st_ctime_ns
  return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, change_time_ns, info.st_mode


def local_revision(path):
  try:
    return _revision(path.lstat())
  except FileNotFoundError:
    return None
  except OSError:
    return UNREADABLE_REVISION


class LocalTiles:
  def __init__(self, path, revision):
    if not revision or not stat.S_ISREG(revision[-1]):
      raise OSError('Local basemap is unavailable')
    flags = os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_NOFOLLOW', 0)
    self.stream = os.fdopen(os.open(path, flags), 'rb')
    try:
      info = os.fstat(self.stream.fileno())
      if _revision(info) != revision:
        raise OSError('Local basemap changed while opening')
      self.size = info.st_size
    except OSError:
      self.close()
      raise

  def read(self, offset, length):
    if not 0 <= length <= MAX_RANGE_BYTES:
      raise ValueError('Local basemap range exceeds limits')
    self.stream.seek(offset)
    return self.stream.read(length)

  def prefetch(self, ranges):
    pass  # Reads use the filesystem page cache.

  def close(self):
    self.stream.close()


def open_local_basemap(path, revision):
  return PMTiles(LocalTiles(path, revision), max_decoded_bytes=MAX_DECODED_BYTES)
