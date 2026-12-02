from types import SimpleNamespace

import pytest

from opendbc.can import CANPacker, CANParser
from opendbc.car import Bus, structs
from opendbc.car.hyundai import pv5_lane_departure
from opendbc.car.hyundai.tests.test_pv5_gear import frame, update
from opendbc.car.hyundai.tests.test_pv5_gear import make_state as make_state
from opendbc.car.hyundai.values import CAR


DBC = "hyundai_canfd_generated"
LANE = "ADRV_0x161"
VIBRATION = "CCNC_0x162"
MS = 1_000_000


class Fixture:
  def __init__(self, monkeypatch):
    self.packer = CANPacker(DBC)
    self.parser = CANParser(DBC, [(LANE, 100), (VIBRATION, 100)], 2)
    self.source = pv5_lane_departure.Pv5LaneDeparture()
    self.now = 10_000 * MS
    self.counter = {LANE: 0, VIBRATION: 0}
    monkeypatch.setattr(pv5_lane_departure, "boot_time_ns", lambda: self.now)

  def frame(self, name, *, src=2, corrupt=False, truncate=False, **fields):
    self.counter[name] = (self.counter[name] + 1) % 256
    address, data, bus = self.packer.make_can_msg(name, src, {"COUNTER": self.counter[name], **fields})
    if corrupt:
      data = bytes([data[0] ^ 1]) + data[1:]
    if truncate:
      data = data[:16]
    return address, data, bus

  def lane(self, left=2, right=2, **kwargs):
    return self.frame(LANE, LANELINE_LEFT=left, LANELINE_RIGHT=right, **kwargs)

  def vib(self, vibrate=0, **kwargs):
    return self.frame(VIBRATION, VIBRATE=vibrate, **kwargs)

  def advance(self, ms, *frames, can_valid=True, timeout=False):
    self.now += ms * MS
    self.parser.update([(self.now, list(frames))])
    return self.publish(can_valid, timeout)

  def publish(self, can_valid=True, timeout=False):
    ret = SimpleNamespace(canValid=can_valid, canTimeout=timeout, pv5OemLaneDepartureLeft=False, pv5OemLaneDepartureRight=False)
    self.source.publish(self.parser, ret)
    return ret.pv5OemLaneDepartureLeft, ret.pv5OemLaneDepartureRight


@pytest.mark.parametrize("order", ["left_first", "vibration_first", "same_batch"])
def test_qualified_warning_in_each_arrival_order(monkeypatch, order):
  f = Fixture(monkeypatch)
  assert f.advance(0, f.lane(), f.vib()) == (False, False)
  if order == "left_first":
    assert f.advance(10, f.lane(left=4)) == (False, False)
    assert f.advance(101, f.vib(1)) == (True, False)
  elif order == "vibration_first":
    assert f.advance(10, f.vib(1)) == (False, False)
    assert f.advance(101, f.lane(left=4)) == (True, False)
  else:
    assert f.advance(10, f.lane(left=4), f.vib(1)) == (True, False)


def test_right_pulse_gap_is_one_episode_with_bounded_release(monkeypatch):
  f = Fixture(monkeypatch)
  assert f.advance(0, f.lane(), f.vib()) == (False, False)
  assert f.advance(10, f.lane(right=4), f.vib(1)) == (False, True)
  for _ in range(25):
    assert f.advance(10, f.lane(right=4), f.vib(1)) == (False, True)
  for _ in range(25):
    assert f.advance(10, f.lane(), f.vib()) == (False, True)
  for _ in range(26):
    assert f.advance(10, f.lane(right=4), f.vib()) == (False, True)
  for _ in range(30):
    assert f.advance(10, f.lane(), f.vib()) == (False, True)
  assert f.advance(1, f.lane(), f.vib()) == (False, False)
  assert f.advance(10, f.lane(left=4), f.vib(1)) == (True, False)


def test_pair_outside_window_or_without_edge_is_silent(monkeypatch):
  f = Fixture(monkeypatch)
  assert f.advance(0, f.lane(left=4), f.vib(1)) == (False, False)
  assert f.advance(10, f.lane(), f.vib()) == (False, False)
  assert f.advance(10, f.lane(), f.vib(1)) == (False, False)
  assert f.advance(102, f.lane(left=4)) == (False, False)


@pytest.mark.parametrize("fault", ["echo", "crc", "dlc", "counter", "timeout", "invalid", "no_rx", "time_reverse"])
def test_unqualified_source_stays_silent_or_clears(monkeypatch, fault):
  f = Fixture(monkeypatch)
  assert f.advance(0, f.lane(), f.vib()) == (False, False)
  if fault in ("echo", "crc", "dlc", "counter"):
    options = {"echo": {"src": 130}, "crc": {"corrupt": True}, "dlc": {"truncate": True}, "counter": {}}[fault]
    if fault == "counter":
      f.counter[LANE] += 1
    assert f.advance(10, f.lane(left=4, **options), f.vib(1)) == (False, False)
  else:
    assert f.advance(10, f.lane(left=4), f.vib(1)) == (True, False)
    if fault == "no_rx":
      f.now += pv5_lane_departure.MAX_AGE_NS + 1
    elif fault == "time_reverse":
      f.now -= MS
    assert f.publish(can_valid=fault != "invalid", timeout=fault == "timeout") == (False, False)


@pytest.mark.parametrize("candidate,not_car", [(CAR.KIA_PV5, False), (CAR.KIA_PV5, True),
                                               (CAR.KIA_EV9, False)])
def test_interface_only_publishes_physical_pv5_camera_input(make_state, monkeypatch, candidate, not_car):
  ci, packer, start = make_state(candidate, not_car=not_car)
  parser = ci.can_parsers[Bus.cam]
  assert pv5_lane_departure.LANE_DISPLAY not in parser.addresses
  assert pv5_lane_departure.VIBRATION_REQUEST not in parser.addresses
  ci.CS.controls_ready_count = 121
  parser.controls_ready = True
  for counter in range(1, 5):
    stamp = start + 10 * MS * counter
    monkeypatch.setattr(pv5_lane_departure, "boot_time_ns", lambda: stamp)
    lane = packer.make_can_msg(LANE, parser.bus, {"COUNTER": counter - 1, "LANELINE_LEFT": 4 if counter == 4 else 2})
    vib = packer.make_can_msg(VIBRATION, parser.bus, {"COUNTER": counter - 1, "VIBRATE": int(counter == 4)})
    ret = update(ci, stamp, frame(ci, packer, counter=counter), lane, vib)
    if candidate == CAR.KIA_PV5:
      assert ret.canValid and not ret.canTimeout
    expected = candidate == CAR.KIA_PV5 and not not_car and counter == 4
    assert ret.pv5OemLaneDepartureLeft == expected
    assert not ret.pv5OemLaneDepartureRight
    with structs.CarState.from_bytes(ret.to_bytes()) as decoded:
      assert decoded.pv5OemLaneDepartureLeft == expected
      assert not decoded.pv5OemLaneDepartureRight
