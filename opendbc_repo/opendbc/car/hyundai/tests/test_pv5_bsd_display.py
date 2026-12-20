from types import SimpleNamespace as NS

import pytest

from opendbc.can import CANParser
from opendbc.car.hyundai.pv5_hyundaicanfd import hkg_can_fd_checksum
from opendbc.car.hyundai.pv5_bsd_display import EarlyBsdDisplay, MIRROR_ADDR, MIRROR_MSG

MS = 1_000_000
START = 10_000 * MS


def frame(counter, mask, *, bus=0, dlc=32, corrupt=False):
  data = bytearray(dlc)
  data[2] = counter
  data[3] = (mask & 1) | ((mask & 2) << 1)
  data[:2] = hkg_can_fd_checksum(MIRROR_ADDR, None, data).to_bytes(2, "little")
  if corrupt:
    data[0] ^= 1
  return MIRROR_ADDR, bytes(data), bus


def reader(bus=0):
  parser = CANParser("hyundai_canfd_generated", [(MIRROR_MSG, float("nan"))], bus)
  return parser, EarlyBsdDisplay()


def observe(parser, display, millis, frames, oem_millis, oem_mask=0, clock_offset_ms=0):
  now = START + millis * MS
  parser.update([(now, frames)])
  oem = START + oem_millis * MS if oem_millis is not None else 0
  return display.update(parser, oem, oem_mask, now, now - clock_offset_ms * MS)


@pytest.mark.parametrize("mask", [1, 2, 3])
def test_early_bsd_wrap_sided_expiry_and_oem_confirmation(mask):
  parser, display = reader()
  assert observe(parser, display, 100, [frame(255, 0)], 75) == (0, 0)
  end = START + 175 * MS
  expected = tuple(end if mask & bit else 0 for bit in (1, 2))
  assert observe(parser, display, 110, [frame(0, mask)], 105) == expected
  assert observe(parser, display, 120, [frame(0, mask)], 105) == expected
  assert observe(parser, display, 150, [], 150, mask) == (0, 0)
  assert observe(parser, display, 160, [frame(0, mask)], 160, 0) == (0, 0)


@pytest.mark.parametrize("next_frame", [frame(2, 1, corrupt=True), frame(2, 1, dlc=24),
                                        frame(3, 1), frame(1, 1), frame(2, 1, bus=2)])
def test_early_bsd_rejects_bad_crc_wrong_dlc_counter_fault_or_wrong_bus(next_frame):
  parser, display = reader()
  observe(parser, display, 100, [frame(1, 0)], 90)
  assert observe(parser, display, 110, [next_frame], 90) == (0, 0)
  assert parser.can_valid  # Missing/invalid optional evidence never invalidates CAN.


def test_early_bsd_blocks_wrong_oem_maturity_and_unobserved_transition():
  parser, display = reader()
  assert observe(parser, display, 100, [frame(1, 1)], 90) == (0, 0)
  assert observe(parser, display, 110, [frame(2, 0)], 100) == (0, 0)
  assert observe(parser, display, 120, [frame(3, 1)], 120) == (0, 0)  # Same batch.
  assert observe(parser, display, 130, [frame(4, 0)], 125) == (0, 0)
  assert observe(parser, display, 140, [frame(5, 1)], 125, 1) == (0, 0)  # Already OEM on.
  assert observe(parser, display, 150, [frame(6, 0), frame(7, 1)], 145) == (0, 0)
  assert observe(parser, display, 160, [frame(8, 1)], None) == (0, 0)


def test_early_bsd_one_side_cancel_other_side_no_extension_and_clock_mapping():
  parser, display = reader()
  observe(parser, display, 100, [frame(1, 0)], 80)
  end = START + 155 * MS
  assert observe(parser, display, 110, [frame(2, 3)], 105, clock_offset_ms=20) == (end, end)
  assert observe(parser, display, 130, [frame(3, 2)], 105, clock_offset_ms=20) == (0, end)
  assert observe(parser, display, 175, [], 150, clock_offset_ms=20) == (0, 0)
  assert observe(parser, display, 174, [frame(4, 3)], 150, clock_offset_ms=20) == (0, 0)


def test_early_bsd_dlc_crc_latest_call_and_mirror_continuity():
  parser, display = reader()
  observe(parser, display, 100, [frame(1, 0)], 80)
  assert observe(parser, display, 751, [frame(2, 1)], 720) == (0, 0)
  observe(parser, display, 760, [frame(3, 0)], 755)
  assert observe(parser, display, 780, [frame(4, 1)], 770)[0] != 0
  assert observe(parser, display, 790, [frame(4, 1, corrupt=True)], 770) == (0, 0)
  parser, display = reader(2)
  observe(parser, display, 100, [frame(1, 0, bus=2)], 80)
  assert observe(parser, display, 110, [frame(2, 1, bus=2)], 105) == (0, 0)
