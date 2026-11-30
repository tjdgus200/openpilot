from binascii import crc_hqx
from struct import pack_into

import pytest

from opendbc.can import CANPacker, CANParser
from opendbc.car import Bus, structs
from opendbc.car.hyundai.tests.test_pv5_gear import make_state as make_state
from opendbc.car.hyundai.values import CAR
from opendbc.car.hyundai.wheel_slip import Pv5WheelSlip

DBC = "hyundai_canfd_generated"
START = 10_000_000_000
MS = 1_000_000


def raw_can_frame(address, counter, *, left_bit=True, right_bit=True, spread=21.0, bus=0, dlc=None):
  payload = bytearray(dlc or (32 if address == 0x60 else 24))
  payload[2] = counter % 256
  if address == 0x60:
    payload[8] = int(left_bit)
    payload[12] = int(right_bit)
  else:
    pack_into("<4H", payload, 8, int((36 + spread) * 32), 36 * 32, 36 * 32, 36 * 32)
  checksum = crc_hqx(payload[2:] + address.to_bytes(2, "little"), 0) ^ {24: 0x819D, 32: 0x9F5B}[len(payload)]
  payload[:2] = checksum.to_bytes(2, "little")
  return address, bytes(payload), bus


def damaged(frame):
  address, payload, bus = frame
  return address, bytes([payload[0] ^ 1]) + payload[1:], bus


@pytest.fixture
def observe():
  parser = CANParser(DBC, [(0x60, 100), (0xA0, 100), (0x35, 50), (0x175, 100)], 0)
  packer = CANPacker(DBC)
  detector = Pv5WheelSlip()

  def sample(clock, counter, *, left_bit=True, right_bit=True, spread=21.0, source_age_ns=0, bus=0,
             bad_crc=None, wrong_dlc=None, duplicate_bad_status=False, omit=(), bad_wheel_speed=None, **state_values):
    frames = [
      raw_can_frame(0x60, counter, left_bit=left_bit, right_bit=right_bit, bus=bus, dlc=wrong_dlc),
      raw_can_frame(0xA0, counter, spread=spread, bus=bus),
      packer.make_can_msg("ACCELERATOR", bus, {"COUNTER": counter % 256, "ACCELERATOR_PEDAL": 100}),
      packer.make_can_msg("TCS", bus, {"COUNTER": counter % 256}),
    ]
    frames = [damaged(frame) if frame[0] == bad_crc else frame for frame in frames if frame[0] not in omit]
    if duplicate_bad_status:
      frames.append(damaged(frames[0]))
    parser.update([(clock - source_age_ns, frames), (clock, [])])
    if bad_wheel_speed is not None:
      parser.vl[0xA0]["WHEEL_SPEED_1"] = bad_wheel_speed
    overrides = dict(canValid=True, canTimeout=False, gearShifter="drive", vEgo=2.0, gasPressed=True, brakePressed=False)
    car_state = structs.CarState(**(overrides | state_values))
    return detector.update(parser, car_state), detector.episode

  return sample


@pytest.mark.parametrize("kwargs", [
  {"left_bit": False}, {"right_bit": False}, {"gearShifter": "park"}, {"gearShifter": "unknown"},
  {"vEgo": 1.999}, {"vEgo": float("nan")}, {"gasPressed": False}, {"brakePressed": True},
  {"canValid": False}, {"canTimeout": True}, {"spread": 20.0}, {"bus": 2},
  {"source_age_ns": 40 * MS + 1}, {"bad_crc": 0x60}, {"bad_crc": 0xA0},
  {"wrong_dlc": 24}, {"duplicate_bad_status": True}, {"omit": (0x35,)}, {"omit": (0x175,)},
  {"bad_wheel_speed": -1.0}, {"bad_wheel_speed": float("nan")}, {"bad_wheel_speed": float("inf")},
])
def test_invalid_or_clear_samples_never_trigger(observe, kwargs):
  assert observe(START, 1, **kwargs) == (False, 0)
  assert observe(START + 10 * MS, 2, **kwargs) == (False, 0)


def test_exact_freshness_speed_spread_and_debounce_boundaries(observe):
  # 20.03125 km/h is the first raw wheel-speed step above the threshold.
  kwargs = dict(source_age_ns=40 * MS, spread=20.03125)
  assert observe(START, 1, **kwargs) == (False, 0)
  assert observe(START + 30 * MS, 2, **kwargs) == (True, 1)


@pytest.mark.parametrize("source", [0x35, 0x175])
def test_pedal_and_brake_sources_age_out_independently(observe, source):
  assert observe(START, 1) == (False, 0)
  assert observe(START + 20 * MS, 2, omit=(source,)) == (True, 1)
  assert observe(START + 40 * MS, 3, omit=(source,)) == (True, 1)
  assert observe(START + 40 * MS + 1, 4, omit=(source,)) == (False, 1)
  assert observe(START + 50 * MS, 5) == (True, 1)


@pytest.mark.parametrize("gap", [30 * MS + 1, 0, -10 * MS])
def test_gap_duplicate_or_clock_reversal_cannot_confirm(observe, gap):
  assert observe(START, 1) == (False, 0)
  assert observe(START + gap, 2) == (False, 0)
  if gap > 0:
    assert observe(START + gap + 10 * MS, 3) == (True, 1)
  else:
    assert observe(START + 10 * MS, 3) == (False, 0)
    assert observe(START + 20 * MS, 4) == (True, 1)


def test_clear_is_continuously_observed_before_a_new_warning(observe):
  assert observe(START, 1) == (False, 0)
  assert observe(START + 10 * MS, 2) == (True, 1)
  assert observe(START + 20 * MS, 3, spread=20.0) == (True, 1)
  assert observe(START + 30 * MS, 4) == (True, 1)
  assert observe(START + 40 * MS, 5, bad_crc=0x60) == (False, 1)
  assert observe(START + 50 * MS, 6, spread=20.0) == (False, 1)
  assert observe(START + 1200 * MS, 7) == (True, 1)
  for i in range(100):
    assert observe(START + (1210 + 10 * i) * MS, 8 + i, spread=20.0) == (True, 1)
  assert observe(START + 2210 * MS, 108, spread=20.0) == (False, 1)
  assert observe(START + 2220 * MS, 109) == (False, 1)
  assert observe(START + 2230 * MS, 110) == (True, 2)


@pytest.mark.parametrize("candidate,not_car,expected", [
  (CAR.KIA_PV5, False, 1), (CAR.KIA_PV5, True, 0), (CAR.KIA_EV6, False, 0),
])
def test_advisory_wired_to_real_pv5_carstate_only(make_state, candidate, not_car, expected):
  ci, packer, now = make_state(candidate, not_car=not_car)
  ci.CP.wheelSpeedFactor = 1.0  # CarInterfaceBase.get_params sets this default on the vehicle.
  ci.CS.controls_ready_count = 124
  for i in range(40):
    frames = [
      packer.make_can_msg("ACCELERATOR", 0, {"GEAR": 5, "COUNTER": 2 * i, "ACCELERATOR_PEDAL": 100}),
      packer.make_can_msg("TCS", 0, {"COUNTER": i}),
      raw_can_frame(0x60, i),
      raw_can_frame(0xA0, i),
      packer.make_can_msg("SCC_CONTROL", ci.can_parsers[Bus.cam].bus, {"COUNTER": i}),
    ]
    ret = ci.update([(now + i * 10 * MS, frames)])
  assert ret.pv5WheelSlipEpisode == expected
  assert ret.pv5WheelSlipActive == bool(expected)
  assert ci.can_parsers[Bus.pt].dat[0x60] == frames[2][1]

  with structs.CarState.from_bytes(ret.to_bytes()) as decoded:
    assert decoded.pv5WheelSlipEpisode == expected
    assert decoded.pv5WheelSlipActive == bool(expected)
