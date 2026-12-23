import os
from typing import cast

from openpilot.system.hardware.base import HardwareBase
from openpilot.system.hardware.tici.hardware import Tici
from openpilot.system.hardware.pc.hardware import Pc

AGNOS = os.path.isfile('/AGNOS')
# Match SCons on Mr.One images that omit the legacy TICI marker.
TICI = AGNOS or os.path.isfile('/TICI')
PC = not TICI


if TICI:
  HARDWARE = cast(HardwareBase, Tici())
else:
  HARDWARE = cast(HardwareBase, Pc())
