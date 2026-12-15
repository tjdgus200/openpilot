"""Optional PV5 kernels. Never build, download, or search the CWD at runtime."""
import ctypes
from functools import lru_cache
import os
from pathlib import Path


@lru_cache(maxsize=1)
def _library():
  if os.environ.get('PV5_RUST_FAST') != '1':
    return None
  path = Path(os.environ.get('PV5_RUST_LIB') or Path(__file__).with_name('libpv5_fast.so'))
  if not path.is_absolute():
    return None
  try:
    lib = ctypes.CDLL(str(path))
    lib.pv5_fast_abi.argtypes = ()
    lib.pv5_fast_abi.restype = ctypes.c_uint32
    return lib if lib.pv5_fast_abi() == 3 else None
  except (AttributeError, OSError, ValueError):
    return None


def bind(name, result, *args):
  lib = _library()
  if lib is None:
    return None
  try:
    fn = lib[name]
    fn.argtypes, fn.restype = args, result
    return fn
  except AttributeError:
    return None
