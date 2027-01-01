"""Optional native CAN loops, selected once when the process starts."""
import os

from ._parser_update import update_frames as update_frames

pack = raw_values = None
if os.environ.get("CARROT_NATIVE_CPU", "1") != "0":
  try:
    from ._can_native import pack as pack, raw_values as raw_values
    from ._can_native import update_frames as update_frames
  except ImportError:
    pass

BACKEND = "cython" if pack is not None else "python"
