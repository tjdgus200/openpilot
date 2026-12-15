"""Optional PV5 kernels. Never build, download, or search the CWD at runtime."""
import ctypes
from functools import lru_cache
import hashlib
import os
from pathlib import Path
import sys

PACKAGED = Path(__file__).resolve().with_name('libpv5_fast.so')
SHA256 = '4cfff02963f4e53a9749ab9ea9e976e563f6944c568010bd94a76074f78905b7'


def _load(path):
  if not path.is_absolute():
    return None
  try:
    lib = ctypes.CDLL(str(path))
    lib.pv5_fast_abi.argtypes = ()
    lib.pv5_fast_abi.restype = ctypes.c_uint32
    return lib if lib.pv5_fast_abi() == 3 else None
  except (AttributeError, OSError, ValueError):
    return None


@lru_cache(maxsize=1)
def packaged():
  """Both managed devices use the exact same committed, locally pinned ELF."""
  try:
    if sys.platform != 'linux' or sys.byteorder != 'little' or os.uname().machine != 'aarch64':
      return None
    if PACKAGED.is_symlink() or not PACKAGED.is_file() or PACKAGED.stat().st_size != 331696:
      return None
    if hashlib.sha256(PACKAGED.read_bytes()).hexdigest() != SHA256:
      return None
    return _load(PACKAGED)
  except (AttributeError, OSError, ValueError):
    return None


@lru_cache(maxsize=1)
def _library():
  if os.environ.get('PV5_RUST_FAST') != '1':
    return None
  custom = os.environ.get('PV5_RUST_LIB')
  if custom and 'PV5_RUST_MANAGED' not in os.environ:
    return _load(Path(custom))  # PC tests only
  return packaged()


def bind(name, result, *args, library=_library):
  lib = library()
  if lib is None:
    return None
  try:
    fn = lib[name]
    fn.argtypes, fn.restype = args, result
    return fn
  except AttributeError:
    return None
