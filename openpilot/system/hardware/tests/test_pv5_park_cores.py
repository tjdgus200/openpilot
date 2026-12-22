from pathlib import Path
import unittest

from openpilot.system.hardware.pv5_park_cores import ParkCores


class FakeCpuSysfs:
  def __init__(self):
    self.online = set(range(8))
    self.present = '0-7'
    self.writes = []
    self.ignore = set()
    self.fail = set()
    self.unreadable = set()

  def read(self, path):
    path = Path(path)
    if path.name in ('present', 'possible'):
      return self.present
    if path.parent.name == 'cpu':
      tail = [str(core) for core in sorted(self.online - set(range(4)))]
      if self.online == set(range(8)):
        return '0-7'
      little = '0-3' if set(range(4)) <= self.online else '0-2'
      return ','.join([little, *tail])
    core = int(path.parent.name[3:])
    if core in self.unreadable:
      raise OSError('injected read failure')
    return '1' if core in self.online else '0'

  def write(self, value, path):
    path = Path(path)
    assert path.name == 'online'
    core = int(path.parent.name[3:])
    assert core in range(4, 8)
    self.writes.append((core, value))
    if (core, value) in self.fail:
      raise OSError('injected write failure')
    if (core, value) in self.ignore:
      return
    if value == '1':
      self.online.add(core)
    else:
      self.online.discard(core)

  def controller(self):
    return ParkCores(self.read, self.write, Path('/fixture/cpu'))


class TestParkCores(unittest.TestCase):
  def test_deep_park_and_restart_recovery(self):
    cpu = FakeCpuSysfs()
    self.assertTrue(cpu.controller().enter())
    self.assertEqual(cpu.online, set(range(4)))
    self.assertEqual(cpu.writes, [(7, '0'), (6, '0'), (5, '0'), (4, '0')])
    self.assertTrue(cpu.controller().restore())
    self.assertEqual(cpu.online, set(range(8)))
    self.assertEqual(cpu.writes[-4:], [(4, '1'), (5, '1'), (6, '1'), (7, '1')])
    self.assertTrue(cpu.controller().restore())
    self.assertEqual(len(cpu.writes), 8)

  def test_entry_readback_mismatch_rolls_back(self):
    cpu = FakeCpuSysfs()
    cpu.ignore.add((6, '0'))
    self.assertFalse(cpu.controller().enter())
    self.assertEqual(cpu.online, set(range(8)))
    self.assertEqual(cpu.writes, [(7, '0'), (6, '0'), (7, '1')])

  def test_restore_attempts_all_cores_and_can_retry(self):
    cpu = FakeCpuSysfs()
    cpu.online = set(range(4))
    cpu.fail.add((4, '1'))
    self.assertFalse(cpu.controller().restore())
    self.assertEqual(cpu.online, set(range(8)) - {4})
    cpu.fail.clear()
    self.assertTrue(cpu.controller().restore())
    self.assertEqual(cpu.writes[-1], (4, '1'))

  def test_unsupported_topology_has_no_writes(self):
    cpu = FakeCpuSysfs()
    cpu.present = '0-9'
    self.assertFalse(cpu.controller().enter())
    self.assertFalse(cpu.controller().restore())
    self.assertEqual(cpu.writes, [])

  def test_missing_big_or_little_core_blocks_entry(self):
    for missing in (3, 6):
      with self.subTest(missing=missing):
        cpu = FakeCpuSysfs()
        cpu.online.remove(missing)
        self.assertFalse(cpu.controller().enter())
        self.assertEqual(cpu.writes, [])

  def test_unreadable_big_core_blocks_entry(self):
    cpu = FakeCpuSysfs()
    cpu.unreadable.add(6)
    self.assertFalse(cpu.controller().enter())
    self.assertEqual(cpu.writes, [])
