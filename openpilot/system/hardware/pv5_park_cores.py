from collections.abc import Callable
from pathlib import Path


CPU_SYSFS = Path('/sys/devices/system/cpu')
BIG_CORES = (4, 5, 6, 7)


class ParkCores:
  """Switch only the Tici big cluster, under the caller's exclusive Park ownership."""

  def __init__(self, read: Callable[[str], str], write: Callable[[str, str], None], root: Path = CPU_SYSFS):
    self.read = read
    self.write = write
    self.root = root

  def _read(self, name: str) -> str:
    try:
      return self.read(str(self.root / name)).strip()
    except OSError:
      return ''

  def supported(self) -> bool:
    return self._read('possible') == '0-7' and self._read('present') == '0-7'

  def _little_online(self) -> bool:
    # Linux emits sorted canonical CPU ranges. All four little cores must stay online.
    first_range = self._read('online').split(',', 1)[0]
    return first_range in ('0-3', '0-4', '0-5', '0-6', '0-7')

  def _set_core(self, core: int, value: str) -> bool:
    name = f'cpu{core}/online'
    current = self._read(name)
    if current == value:
      return True
    if current not in ('0', '1'):
      return False
    try:
      self.write(value, str(self.root / name))
    except OSError:
      return False
    return self._read(name) == value

  def available(self) -> bool:
    return (self.supported() and self._read('online') == '0-7'
            and all(self._read(f'cpu{core}/online') == '1' for core in BIG_CORES))

  def enter(self) -> bool:
    if not self.available():
      return False
    for core in reversed(BIG_CORES):
      if not self._little_online() or not self._set_core(core, '0'):
        self.restore()
        return False
    if self._read('online') != '0-3':
      self.restore()
      return False
    return True

  def restore(self) -> bool:
    if not self.supported():
      return False
    restored = True
    for core in BIG_CORES:
      # A failed core must not stop the remaining cores from coming back up.
      restored = self._set_core(core, '1') and restored
    return restored and self._read('online') == '0-7'
