import pytest

from opendbc.can import CANPacker, CANParser
from opendbc.car.hyundai.pv5_bsd_display import side_object_mask
from opendbc.car.hyundai.pv5_rear_gap import pv5_oem_bsd_inputs, REAR_INPUT_MAX_AGE_NS
from opendbc.car.hyundai.pv5_hyundaicanfd import hkg_can_fd_checksum


NAME = "BLINDSPOTS_REAR_CORNERS"
ADDRESS = 0x1BA
START = 20_000_000_000
STEP = 20_000_000
INVALID = (0, 0)


@pytest.fixture
def wire():
  return CANPacker("hyundai_canfd_generated"), CANParser("hyundai_canfd_generated", [(NAME, 50)], 0)


def pv5_side_object_inputs(parser, now, drive, speed):
  stamp, _, _ = pv5_oem_bsd_inputs(parser, now)
  mask = side_object_mask(parser, now, stamp, drive, speed)
  return mask, stamp if mask else 0


def receive(wire, stamp, counter=1, bus=0, **fields):
  packer, parser = wire
  parser.update([(stamp, [packer.make_can_msg(NAME, bus, dict(fields, COUNTER=counter))])])
  return parser


def test_decodes_only_the_two_side_object_bits(wire):
  parser = receive(wire, START, INDICATOR_LEFT_THREE=1, INDICATOR_RIGHT_THREE=1)
  assert pv5_side_object_inputs(parser, START, True, 0.0) == (3, START)

  parser = receive(wire, START + STEP, counter=2, INDICATOR_LEFT_THREE=1)
  assert pv5_side_object_inputs(parser, START + STEP, True, 1.5) == (1, START + STEP)

  parser = receive(wire, START + 2 * STEP, counter=3, INDICATOR_RIGHT_THREE=1)
  assert pv5_side_object_inputs(parser, START + 2 * STEP, True, 0.8) == (2, START + 2 * STEP)

  parser = receive(wire, START + 3 * STEP, counter=4)
  assert pv5_side_object_inputs(parser, START + 3 * STEP, True, 0.0) == INVALID


@pytest.mark.parametrize("speed", [-0.001, 1.500001, float("nan"), float("inf")])
def test_speed_gate_fails_closed(wire, speed):
  parser = receive(wire, START, INDICATOR_LEFT_THREE=1)
  assert pv5_side_object_inputs(parser, START, True, speed) == INVALID


def test_unrelated_bits_in_byte_16_do_not_set_observation(wire):
  packer, parser = wire
  address, data, bus = packer.make_can_msg(NAME, 0, {"COUNTER": 1})
  payload = bytearray(data)
  payload[16] = 0xA0
  payload[:2] = hkg_can_fd_checksum(ADDRESS, None, payload).to_bytes(2, "little")
  parser.update([(START, [(address, bytes(payload), bus)])])
  assert pv5_side_object_inputs(parser, START, True, 0.2) == INVALID


def test_unknown_or_non_drive_gear_fails_closed(wire):
  parser = receive(wire, START, INDICATOR_RIGHT_THREE=1)
  assert pv5_side_object_inputs(parser, START, False, 0.0) == INVALID


def test_bus_zero_and_accepted_frame_are_required(wire):
  parser = receive(wire, START, bus=1, INDICATOR_LEFT_THREE=1)
  assert pv5_side_object_inputs(parser, START, True, 0.2) == INVALID

  parser = receive(wire, START, bus=0, INDICATOR_LEFT_THREE=1)
  assert pv5_side_object_inputs(parser, START + REAR_INPUT_MAX_AGE_NS - 1, True, 0.2) == (1, START)
  assert pv5_side_object_inputs(parser, START + REAR_INPUT_MAX_AGE_NS, True, 0.2) == INVALID


def test_new_bad_checksum_does_not_retain_previous_observation(wire):
  packer, parser = wire
  receive(wire, START, INDICATOR_LEFT_THREE=1)
  assert pv5_side_object_inputs(parser, START, True, 0.2) == (1, START)

  address, bad, bus = packer.make_can_msg(NAME, 0, {"COUNTER": 2, "INDICATOR_RIGHT_THREE": 1})
  parser.update([(START + STEP, [(address, bytes([bad[0] ^ 1]) + bad[1:], bus)])])
  assert pv5_side_object_inputs(parser, START + STEP, True, 0.2) == INVALID


def test_duplicate_counter_does_not_retain_previous_observation(wire):
  parser = receive(wire, START, INDICATOR_LEFT_THREE=1)
  assert pv5_side_object_inputs(parser, START, True, 0.2) == (1, START)
  receive(wire, START + STEP, counter=1, INDICATOR_RIGHT_THREE=1)
  assert pv5_side_object_inputs(parser, START + STEP, True, 0.2) == INVALID


def test_wrong_dlc_and_bus_timeout_fail_closed(wire):
  packer, parser = wire
  address, data, bus = packer.make_can_msg(NAME, 0, {"COUNTER": 1, "INDICATOR_LEFT_THREE": 1})
  payload = bytearray(data[:16])
  # Keep the required DLC wrong while preserving a valid checksum for the bytes received.
  payload[:2] = hkg_can_fd_checksum(ADDRESS, None, payload).to_bytes(2, "little")
  parser.update([(START, [(address, bytes(payload), bus)])])
  assert pv5_side_object_inputs(parser, START, True, 0.2) == INVALID

  parser = receive(wire, START, INDICATOR_LEFT_THREE=1)
  parser._last_update_nanos = START + 1_000_000_000
  assert pv5_side_object_inputs(parser, START + 1_000_000_000, True, 0.2) == INVALID
