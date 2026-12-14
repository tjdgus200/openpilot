from binascii import crc_hqx
from types import SimpleNamespace

import pytest

from opendbc.car import Bus, structs
from opendbc.car.hyundai.pv5_oem_navi import (DISPLAY_MAP_MAX_AGE_NS, DISPLAY_TBT_MAX_AGE_NS, HDA_ADDRESS,
                                               HDA_MESSAGE, POSITION_ADDRESS, TBT_ADDRESS, TBT_MAX_AGE_NS,
                                               Pv5OemNavi, decode_pv5_oem_navi)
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


def camera_line_frame(counter, byte4):
  # Explicit wire bytes keep signal and counter offsets independent of decoder.
  data = bytearray(16)
  data[2] = counter
  data[4] = byte4
  return checked(bytes(data), 0x230)


def test_camera_line_count_requires_two_contiguous_good_bus1_frames():
  observer = Pv5OemNavi()
  pt = SimpleNamespace(bus=0, ts_nanos={}, dat={})

  def read(stamp, counter, count):
    ret = structs.CarState.new_message()
    observer.update([(stamp, [(0x230, camera_line_frame(counter, count), 1)])], pt, ret)
    return ret

  assert read(START, 0x10, 0x05).pv5CameraLineCountMonoTime == 0
  ret = read(START + 20_000_000, 0x11, 0x05)
  assert ret.pv5CameraLineCountCandidate == 5
  assert ret.pv5CameraLineCountMonoTime == START + 20_000_000
  # The same identifier on the pt bus is ignored.
  ret = structs.CarState.new_message()
  observer.update([(START + 30_000_000, [(0x230, camera_line_frame(0x12, 0x06), 0)])], pt, ret)
  assert ret.pv5CameraLineCountCandidate == 5
  assert ret.pv5CameraLineCountMonoTime == START + 20_000_000


@pytest.mark.parametrize("frames", [
  [(0x10, 0x02), (0x21, 0x02)],  # low-nibble continuity is not full counter continuity
  [(0x10, 0x02), (0x11, 0x07)],  # out-of-range candidate
])
def test_camera_line_count_fails_closed_on_counter_reset_or_bad_candidate(frames):
  observer = Pv5OemNavi()
  pt = SimpleNamespace(bus=0, ts_nanos={}, dat={})
  ret = structs.CarState.new_message()
  observer.update([(START + i * 10_000_000, [(0x230, camera_line_frame(counter, byte4), 1)])
                   for i, (counter, byte4) in enumerate(frames)], pt, ret)
  assert ret.pv5CameraLineCountMonoTime == 0
  assert ret.pv5CameraLineCountCandidate == 0


def test_camera_line_count_bad_crc_staleness_and_timestamp_reversal_clear():
  observer = Pv5OemNavi()
  pt = SimpleNamespace(bus=0, ts_nanos={}, dat={}, _last_update_nanos=START)
  first, second = camera_line_frame(0x10, 0x01), camera_line_frame(0x11, 0x01)
  ret = structs.CarState.new_message()
  observer.update([(START, [(0x230, first, 1)]), (START + 10_000_000, [(0x230, second, 1)])], pt, ret)
  assert ret.pv5CameraLineCountMonoTime == START + 10_000_000

  damaged = bytes([second[0] ^ 1]) + second[1:]
  ret = structs.CarState.new_message()
  observer.update([(START + 20_000_000, [(0x230, damaged, 1)])], pt, ret)
  assert ret.pv5CameraLineCountMonoTime == 0

  observer = Pv5OemNavi()
  ret = structs.CarState.new_message()
  observer.update([(START, [(0x230, first, 1)]), (START + 10_000_000, [(0x230, second, 1)])], pt, ret)
  pt._last_update_nanos = START + 160_000_001
  ret = structs.CarState.new_message()
  observer.update([], pt, ret)
  assert ret.pv5CameraLineCountMonoTime == 0

  ret = structs.CarState.new_message()
  observer.update([(START - 1, [(0x230, first, 1)])], pt, ret)
  assert ret.pv5CameraLineCountMonoTime == 0


def test_camera_line_counter_wraps_at_full_byte_boundary():
  observer = Pv5OemNavi()
  pt = SimpleNamespace(bus=0, ts_nanos={}, dat={})
  ret = structs.CarState.new_message()
  observer.update([(START, [(0x230, camera_line_frame(0xFF, 0x05), 1)]),
                   (START + 10_000_000, [(0x230, camera_line_frame(0x00, 0x05), 1)])], pt, ret)
  assert ret.pv5CameraLineCountCandidate == 5
  assert ret.pv5CameraLineCountMonoTime == START + 10_000_000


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


def test_display_cache_retains_source_stamp_across_sparse_and_malformed_frames():
  observer = Pv5OemNavi()
  pt = SimpleNamespace(bus=0, ts_nanos={}, dat={}, _last_update_nanos=START)
  position = bytearray(16)
  position[14] = 3 << 2
  ret = structs.CarState.new_message()
  observer.update([(START, [(TBT_ADDRESS, RECORDED_RIGHT_900, 0), (POSITION_ADDRESS, checked(bytes(position), POSITION_ADDRESS), 0)])], pt, ret)
  assert ret.pv5VehicleMapLaneCountValid and ret.pv5VehicleMapLaneCountCode == 3
  assert ret.pv5VehicleMapLaneCountMonoTime == START
  assert ret.pv5VehicleTbtValid and ret.pv5VehicleTbtDistanceM == 900
  assert ret.pv5VehicleTbtMonoTime == START

  # No packet batch or a malformed frame does not refresh or erase good display evidence.
  pt._last_update_nanos = START + 1_000_000_000
  ret = structs.CarState.new_message()
  observer.update([], pt, ret)
  assert not ret.vehicleNaviTurnValid  # existing actuation-linked behavior is unchanged
  assert ret.pv5VehicleMapLaneCountValid and ret.pv5VehicleMapLaneCountMonoTime == START
  assert ret.pv5VehicleTbtValid and ret.pv5VehicleTbtMonoTime == START

  bad_tbt = bytes([RECORDED_RIGHT_900[0] ^ 1]) + RECORDED_RIGHT_900[1:]
  good_position = checked(bytes(position), POSITION_ADDRESS)
  bad_position = bytes([good_position[0] ^ 1]) + good_position[1:]
  pt._last_update_nanos = START + 2_000_000_000
  ret = structs.CarState.new_message()
  observer.update([(START + 2_000_000_000, [(TBT_ADDRESS, bad_tbt, 0), (POSITION_ADDRESS, bad_position, 0)])], pt, ret)
  assert ret.pv5VehicleMapLaneCountValid and ret.pv5VehicleMapLaneCountMonoTime == START
  assert ret.pv5VehicleTbtValid and ret.pv5VehicleTbtMonoTime == START


def test_display_cache_expiry_and_valid_invalid_map_code_clear():
  observer = Pv5OemNavi()
  pt = SimpleNamespace(bus=0, ts_nanos={}, dat={}, _last_update_nanos=START)
  position = bytearray(16)
  position[14] = 7 << 2
  ret = structs.CarState.new_message()
  observer.update([(START, [(POSITION_ADDRESS, checked(bytes(position), POSITION_ADDRESS), 0), (TBT_ADDRESS, RECORDED_RIGHT_900, 0)])], pt, ret)
  assert ret.pv5VehicleMapLaneCountValid and ret.pv5VehicleMapLaneCountCode == 7
  assert ret.pv5VehicleTbtValid

  # A well-formed but unsupported/zero map code explicitly clears map count.
  invalid_position = bytearray(16)
  invalid_position[14] = 8 << 2
  pt._last_update_nanos = START + 1
  ret = structs.CarState.new_message()
  observer.update([(START + 1, [(POSITION_ADDRESS, checked(bytes(invalid_position), POSITION_ADDRESS), 0)])], pt, ret)
  assert not ret.pv5VehicleMapLaneCountValid
  assert ret.pv5VehicleTbtValid

  # A later good map sample starts a new retention interval after the explicit clear.
  refreshed_position = bytearray(16)
  refreshed_position[14] = 5 << 2
  pt._last_update_nanos = START + 2
  ret = structs.CarState.new_message()
  observer.update([(START + 2, [(POSITION_ADDRESS, checked(bytes(refreshed_position), POSITION_ADDRESS), 0)])], pt, ret)
  assert ret.pv5VehicleMapLaneCountValid and ret.pv5VehicleMapLaneCountCode == 5
  assert ret.pv5VehicleMapLaneCountMonoTime == START + 2

  # Source samples remain valid at the inclusive deadline; expire one ns later.
  pt._last_update_nanos = START + DISPLAY_TBT_MAX_AGE_NS
  ret = structs.CarState.new_message()
  observer.update([], pt, ret)
  assert ret.pv5VehicleTbtValid
  assert ret.pv5VehicleMapLaneCountValid
  pt._last_update_nanos += 1
  ret = structs.CarState.new_message()
  observer.update([], pt, ret)
  assert not ret.pv5VehicleTbtValid and ret.pv5VehicleMapLaneCountValid

  pt._last_update_nanos = START + 2 + DISPLAY_MAP_MAX_AGE_NS
  ret = structs.CarState.new_message()
  observer.update([], pt, ret)
  assert ret.pv5VehicleMapLaneCountValid
  pt._last_update_nanos += 1
  ret = structs.CarState.new_message()
  observer.update([], pt, ret)
  assert not ret.pv5VehicleMapLaneCountValid


def test_checksum_valid_non_maneuver_immediately_clears_display_tbt():
  observer = Pv5OemNavi()
  pt = SimpleNamespace(bus=0, ts_nanos={}, dat={}, _last_update_nanos=START)
  ret = structs.CarState.new_message()
  observer.update([(START, [(TBT_ADDRESS, RECORDED_RIGHT_900, 0)])], pt, ret)
  assert ret.pv5VehicleTbtValid

  compass = bytearray(RECORDED_RIGHT_900)
  compass[8] = 0x08
  pt._last_update_nanos = START + 1
  ret = structs.CarState.new_message()
  observer.update([(START + 1, [(TBT_ADDRESS, checked(bytes(compass)), 0)])], pt, ret)
  assert not ret.pv5VehicleTbtValid


def test_valid_tbt_clear_precedes_distance_validation_and_position_offset_reset():
  observer = Pv5OemNavi()
  pt = SimpleNamespace(bus=0, ts_nanos={}, dat={}, _last_update_nanos=START)
  position = bytearray(16)
  position[14] = 2 << 2
  ret = structs.CarState.new_message()
  observer.update([(START, [(TBT_ADDRESS, RECORDED_RIGHT_900, 0),
                            (POSITION_ADDRESS, checked(bytes(position), POSITION_ADDRESS), 0)])], pt, ret)
  assert ret.pv5VehicleTbtValid and ret.pv5VehicleMapLaneCountValid

  # A valid compass frame clears even with an unavailable distance sentinel.
  compass = bytearray(RECORDED_RIGHT_900)
  compass[8] = 0x08
  compass[12:14] = b"\xff\xff"
  pt._last_update_nanos = START + 1
  ret = structs.CarState.new_message()
  observer.update([(START + 1, [(TBT_ADDRESS, checked(bytes(compass)), 0)])], pt, ret)
  assert not ret.pv5VehicleTbtValid and ret.pv5VehicleMapLaneCountValid

  # A checksum-valid position with the invalid 13-bit offset clears its count.
  invalid_offset = bytearray(position)
  invalid_offset[8:10] = (0x1FFF).to_bytes(2, "little")
  pt._last_update_nanos = START + 2
  ret = structs.CarState.new_message()
  observer.update([(START + 2, [(POSITION_ADDRESS, checked(bytes(invalid_offset), POSITION_ADDRESS), 0)])], pt, ret)
  assert not ret.pv5VehicleMapLaneCountValid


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
  ci.update([(stamp, [(0x230, camera_line_frame(23, 3), bus + 1)])])
  stamp += 30_000_000
  ret = ci.update([(stamp, [(TBT_ADDRESS, RECORDED_RIGHT_900, bus), (0x230, camera_line_frame(24, 3), bus + 1)])])
  assert ret.pv5CameraLineCountMonoTime == (stamp if expected else 0)
  assert ret.vehicleNaviTurnValid == expected
  assert ret.vehicleNaviTurnMonoTime == (stamp if expected else 0)
  assert ret.vehicleNaviTurnNextDistance == 0
