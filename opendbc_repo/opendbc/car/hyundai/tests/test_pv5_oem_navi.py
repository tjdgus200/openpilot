from binascii import crc_hqx
from types import SimpleNamespace

import pytest

from opendbc.car import Bus, structs
from opendbc.car.hyundai.pv5_oem_navi import HDA_ADDRESS, HDA_MESSAGE, TBT_ADDRESS, TBT_MAX_AGE_NS, Pv5OemNavi, decode_pv5_oem_navi


from opendbc.car.hyundai.tests.test_pv5_gear import make_state as make_state
from opendbc.car.hyundai.values import CAR


START = 10_000_000_000
RECORDED_RIGHT_1200 = bytes.fromhex("998a3c0000000000430000000100f1200012000001000000")
RECORDED_RIGHT_900 = bytes.fromhex("024e660000000000430000008403f0000100010014000000")
RECORDED_RIGHT_0 = bytes.fromhex("ab39500000000000430000000000f0000000050014000000")


def checked(data, address=TBT_ADDRESS):
  xor = 0x819D if len(data) == 24 else 0x041D
  crc = crc_hqx(data[2:] + address.to_bytes(2, "little"), 0) ^ xor
  return crc.to_bytes(2, "little") + data[2:]


@pytest.mark.parametrize("data,distance", [
  (RECORDED_RIGHT_1200, 1200),
  (RECORDED_RIGHT_900, 900),
  (RECORDED_RIGHT_0, 0),
])
def test_recorded_countdown_leaves_next_distance_unknown(data, distance):
  assert decode_pv5_oem_navi(data) == (2, distance, 0, 0x43)


@pytest.mark.parametrize("extra_data", [
  bytes.fromhex("000000ffff"),
  bytes.fromhex("12a5c90200"),
  bytes.fromhex("ffffffffff"),
])
def test_unverified_second_maneuver_bytes_do_not_change_first(extra_data):
  data = bytearray(RECORDED_RIGHT_900)
  data[17:22] = extra_data
  assert decode_pv5_oem_navi(checked(bytes(data))) == (2, 900, 0, 0x43)


def test_latest_validity_with_same_address_camera_and_replay_clock():
  observer = Pv5OemNavi()
  pt = SimpleNamespace(bus=0, ts_nanos={}, dat={})
  def read(stamp, *frames):
    ret = structs.CarState.new_message()
    observer.update([(stamp, frames)], pt, ret)
    return ret

  assert not read(START, (TBT_ADDRESS, RECORDED_RIGHT_900, 2)).vehicleNaviTurnValid
  first = read(START + 1, (TBT_ADDRESS, RECORDED_RIGHT_900, 0))
  assert first.vehicleNaviTurnValid and first.vehicleNaviTurnMonoTime == START + 1
  assert not first.vehicleNaviAvailable

  same_addr_cam = (TBT_ADDRESS, bytes(32), 2)
  still = read(START + 1 + TBT_MAX_AGE_NS, same_addr_cam)
  assert still.vehicleNaviTurnValid and still.vehicleNaviTurnMonoTime == START + 1
  assert not read(START + 2 + TBT_MAX_AGE_NS).vehicleNaviTurnValid

  assert read(START + 3 + TBT_MAX_AGE_NS, (TBT_ADDRESS, RECORDED_RIGHT_0, 0)).vehicleNaviTurnValid
  assert not read(START + 4 + TBT_MAX_AGE_NS, (TBT_ADDRESS, bytes(32), 0)).vehicleNaviTurnValid
  assert not read(START + 3 + TBT_MAX_AGE_NS, (TBT_ADDRESS, RECORDED_RIGHT_0, 0)).vehicleNaviTurnValid


@pytest.mark.parametrize("changes", [
  {3: 1}, {22: 1}, {8: 8}, {8: 9}, {8: 0x92}, {9: 255, 10: 255},
  {12: 255, 13: 255}, {14: 15}, {14: 1, 15: 0xA0},
])
def test_checksum_valid_but_unsupported_and_invalid(changes):
  altered = bytearray(RECORDED_RIGHT_900)
  for offset, value in changes.items():
    altered[offset] = value
  assert decode_pv5_oem_navi(checked(bytes(altered))) is None


def test_invalid_checksum_and_loss_of_can_do_not_retain_old_maneuver():
  observer = Pv5OemNavi()
  pt = SimpleNamespace(bus=0, ts_nanos={}, dat={})

  ret = structs.CarState.new_message()
  observer.update([(START, [(TBT_ADDRESS, RECORDED_RIGHT_900, 0)])], pt, ret)
  assert ret.vehicleNaviTurnValid
  ret = structs.CarState.new_message()
  bad = bytes([RECORDED_RIGHT_900[0] ^ 1]) + RECORDED_RIGHT_900[1:]
  observer.update([(START + 1, [(TBT_ADDRESS, bad, 0)])], pt, ret)
  assert not ret.vehicleNaviTurnValid

  ret = structs.CarState.new_message()
  observer.update([(START + 2, [(TBT_ADDRESS, RECORDED_RIGHT_0, 0)])], pt, ret)
  assert ret.vehicleNaviTurnValid
  ret = structs.CarState.new_message()
  observer.update([], pt, ret)
  assert not ret.vehicleNaviTurnValid and ret.vehicleNaviTurnInfo == -1


@pytest.mark.parametrize("icon,link_class,age,expected", [
  (0x47, 2, 0, 3),
  (0x47, 5, 0, 1),
  (0x47, 2, TBT_MAX_AGE_NS, -1),
  (0x48, 1, 0, 9),
  (0x48, 3, 0, 9),
  (0x48, 5, 0, 7),
  (0x48, 5, -1, -1),
  (0x48, 5, TBT_MAX_AGE_NS, -1),
  (0x48, 0, 0, -1),
  (0x48, 7, 0, -1),
])
def test_contextual_icon_requires_current_or_prior_road_class(icon, link_class, age, expected):
  observer = Pv5OemNavi()
  hda = bytearray(16)
  hda[8] = link_class
  pt = SimpleNamespace(bus=0, ts_nanos={HDA_MESSAGE: {"LinkClass": START}}, dat={HDA_ADDRESS: checked(bytes(hda), HDA_ADDRESS)})
  data = bytearray(RECORDED_RIGHT_900)
  data[8] = icon
  data[20:22] = b"\xff\xff"

  ret = structs.CarState.new_message()
  observer.update([(START + age, [(TBT_ADDRESS, checked(bytes(data)), 0)])], pt, ret)
  assert ret.vehicleNaviTurnInfo == expected
  assert ret.vehicleNaviTurnValid == (expected != -1)
  assert ret.vehicleNaviTurnNextDistance == 0


def test_schema_roundtrip_and_defaults():
  cs = structs.CarState.new_message()
  assert (cs.vehicleNaviTurnInfo, cs.vehicleNaviTurnMonoTime, cs.vehicleNaviTurnValid) == (-1, 0, False)
  cs.vehicleNaviTurnInfo = 4
  cs.vehicleNaviTurnDistance = 900
  cs.vehicleNaviTurnNextDistance = 30
  cs.vehicleNaviTurnDisplayType = 0x42
  cs.vehicleNaviTurnMonoTime = START
  cs.vehicleNaviTurnValid = True
  with structs.CarState.from_bytes(cs.to_bytes()) as decoded:
    assert (decoded.vehicleNaviTurnInfo, decoded.vehicleNaviTurnDistance, decoded.vehicleNaviTurnNextDistance,
            decoded.vehicleNaviTurnDisplayType, decoded.vehicleNaviTurnMonoTime, decoded.vehicleNaviTurnValid) == (4, 900, 30, 0x42, START, True)




@pytest.mark.parametrize("candidate,not_car,expected", [
  (CAR.KIA_PV5, False, True),
  (CAR.KIA_PV5, True, False),
  (CAR.KIA_EV6, False, False),
])
def test_interface_publishes_only_for_real_pv5(make_state, candidate, not_car, expected):
  ci, _, stamp = make_state(candidate, not_car=not_car)
  bus = ci.can_parsers[Bus.pt].bus
  ret = ci.update([(stamp, [(TBT_ADDRESS, RECORDED_RIGHT_900, bus)])])
  assert ret.vehicleNaviTurnValid == expected
  assert ret.vehicleNaviTurnMonoTime == (stamp if expected else 0)
  assert ret.vehicleNaviTurnNextDistance == 0
