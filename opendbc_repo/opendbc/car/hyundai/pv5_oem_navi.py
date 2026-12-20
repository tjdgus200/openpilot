"""Read-only observation of the PV5 ECAN turn-by-turn message."""

from opendbc.car.hyundai.pv5_hyundaicanfd import hkg_can_fd_checksum
from opendbc.car.hyundai.pv5_convenience import ConvenienceSignals

TBT_ADDRESS = 0x2A3
TBT_MAX_AGE_NS = 2_000_000_000
DISPLAY_TBT_MAX_AGE_NS = 3_000_000_000
DISPLAY_MAP_MAX_AGE_NS = 10_000_000_000
POSITION_ADDRESS = 0x363
POSITION_LENGTH = 16
DISPLAY_MAP_LANE_COUNTS = range(1, 8)
_CLEAR_TBT = object()
HDA_ADDRESS = 0x364
HDA_MESSAGE = "CANFD_HDA_INFO_364"
HDA_MAX_AGE_NS = 1_000_000_000
CONTROLLED_ACCESS_LINK_CLASSES = (1, 2, 3)  # Freeway, IC, JC
CAMERA_LINE_COUNT_ADDRESS = 0x230
CAMERA_LINE_COUNT_MAX_AGE_NS = 150_000_000
OEM_LANE_GEOMETRY_ADDRESS = 0x1B5
OEM_LANE_GEOMETRY_LENGTH = 32
OEM_LANE_GEOMETRY_MAX_AGE_NS = 200_000_000
OEM_LANE_GEOMETRY_PAIR_MAX_GAP_NS = 100_000_000
_LANE_POSITION_SCALE = 0.0039625

# Stock ccNC icon mappings from the upstream 24-byte TBT decoder.
# Unknown icons, route reset and compass modes have no usable turn.
TURN_INFO = {
  0x46: 1,
  0x43: 2, 0x63: 2,
  0x41: 3,
  0x42: 4, 0x93: 4, 0x95: 4, 0xA1: 4, 0xA4: 4, 0x11: 4,
  0xB2: 6, 0x30: 6,
  0x70: 8, 0x72: 8,
  0x2C: 9, 0x2E: 9, 0x4C: 9, 0x54: 9, 0x58: 9, 0x5B: 9, 0x73: 9, 0x77: 9, 0xB7: 9,
}


def _checksum_valid(address, data):
  return int.from_bytes(data[:2], "little") == hkg_can_fd_checksum(address, None, data)


def _decode_distance(raw, scale, decimal):
  if raw == 0xFFFF or scale not in (0, 1) or (scale == 1 and decimal > 9):
    return None
  return raw * 1000 + decimal * 100 if scale == 1 else raw


def _decode_turn(data, link_class):
  icon, direction = data[8], data[11]
  if icon == 0x47 or (icon == 0x0D and 0x20 <= direction <= 0x2F):
    turns = (1, 3)
  elif icon == 0x51 or (icon == 0x2C and direction == 0x0C):
    turns = (2, 4)
  elif icon == 0x48:
    turns = (7, 9)
  elif icon == 0x0D:
    if direction == 0:
      return 3
    return 4 if direction == 3 else 9
  else:
    return TURN_INFO.get(icon)

  if link_class not in (1, 2, 3, 4, 5, 6):
    return None
  return turns[1] if link_class in CONTROLLED_ACCESS_LINK_CLASSES else turns[0]


def _decode_pv5_oem_navi_state(data, link_class=None):
  if (len(data) != 24 or any(data[3:8]) or any(data[22:24]) or
      not _checksum_valid(TBT_ADDRESS, data)):
    return None

  # These are explicit navigation-state transitions, not malformed turn
  # samples. Clear even when the distance fields carry their unavailable code.
  turn = _decode_turn(data, link_class)
  if data[9:11] == b"\xff\xff" or turn is None:
    return _CLEAR_TBT

  distance = _decode_distance(int.from_bytes(data[12:14], "little"), data[14] & 0xF, data[15] >> 4)
  if distance is None:
    return None

  # The second-maneuver bytes have no verified distance encoding. Zero means unknown in CarState.
  return turn, distance, 0, data[8]


def decode_pv5_oem_navi(data, link_class=None):
  """Decode a supported maneuver; malformed or non-maneuver frames return None."""
  state = _decode_pv5_oem_navi_state(data, link_class)
  return state if isinstance(state, tuple) else None


def _road_class(pt_parser, timestamp):
  stamp = pt_parser.ts_nanos.get(HDA_MESSAGE, {}).get("LinkClass", 0)
  data = pt_parser.dat.get(HDA_ADDRESS, b"")
  if stamp > 0 and 0 <= timestamp - stamp <= HDA_MAX_AGE_NS and len(data) == 16 and _checksum_valid(HDA_ADDRESS, data):
    return data[8] & 7
  return None


def _decode_oem_lane_geometry(data):
  """Decode the bilateral quality-3 lane positions from the PV5 camera frame."""
  if len(data) != OEM_LANE_GEOMETRY_LENGTH or not _checksum_valid(OEM_LANE_GEOMETRY_ADDRESS, data):
    return None
  word = int.from_bytes(data, 'little')
  lanes = []
  for base, curve_start in ((24, 64), (96, 128)):
    quality = (word >> base) & 7
    raw_position = ((word >> (base + 5)) + 8192) % 16384 - 8192
    raw_curve = ((word >> curve_start) + 32768) % 65536 - 32768
    # Exclude sentinel/saturated values. The exact OEM curve convention is not
    # needed by the advisory consumer; it is only used as a validity guard.
    if quality != 3 or abs(raw_position) >= 511 or abs(raw_curve) >= 32767:
      return None
    lanes.append((quality, raw_position * _LANE_POSITION_SCALE))
  if not lanes[0][1] < lanes[1][1]:
    return None
  return lanes


class Pv5OemNavi:
  def __init__(self):
    self._convenience = ConvenienceSignals()
    self._last_batch_time = 0
    self._sample_time = 0
    self._sample = None
    self._display_tbt_time = 0
    self._display_tbt_sample = None
    self._display_map_time = 0
    self._display_map_count = None
    self._oem_lane_geometry = None
    self._oem_lane_counter = None
    self._oem_lane_candidate = None
    self._clear_camera_line()

  def _clear_display(self):
    self._convenience.reset()
    self._display_tbt_time = 0
    self._display_tbt_sample = None
    self._display_map_time = 0
    self._display_map_count = None
    self._oem_lane_geometry = None
    self._oem_lane_counter = None
    self._oem_lane_candidate = None
    self._clear_camera_line()

  def _publish_display(self, now, ret):
    if (self._oem_lane_geometry is not None and
        0 <= now - self._oem_lane_geometry[0] <= OEM_LANE_GEOMETRY_MAX_AGE_NS):
      stamp, left, right = self._oem_lane_geometry
      geometry = getattr(ret, 'pv5OemLaneGeometry', None)
      if geometry is not None:
        geometry.monoTime = stamp
        geometry.left.quality, geometry.left.position = left
        geometry.right.quality, geometry.right.position = right
    elif self._oem_lane_geometry is not None:
      self._oem_lane_geometry = None
    if self._camera_line_time and not 0 <= now - self._camera_line_time <= CAMERA_LINE_COUNT_MAX_AGE_NS:
      self._clear_camera_line()
    if self._camera_line_count is not None:
      ret.pv5CameraLineCountCandidate = self._camera_line_count
      ret.pv5CameraLineCountMonoTime = self._camera_line_time

    if (self._display_map_count is not None and self._display_map_time > 0 and
        0 <= now - self._display_map_time <= DISPLAY_MAP_MAX_AGE_NS):
      ret.pv5VehicleMapLaneCountCode = self._display_map_count
      ret.pv5VehicleMapLaneCountValid = True
      ret.pv5VehicleMapLaneCountMonoTime = self._display_map_time
    elif self._display_map_count is not None:
      self._display_map_count = None
      self._display_map_time = 0

    if (self._display_tbt_sample is not None and self._display_tbt_time > 0 and
        0 <= now - self._display_tbt_time <= DISPLAY_TBT_MAX_AGE_NS):
      turn, distance, _, icon = self._display_tbt_sample
      ret.pv5VehicleTbtTurnInfo = turn
      ret.pv5VehicleTbtDistanceM = distance
      ret.pv5VehicleTbtIcon = icon
      ret.pv5VehicleTbtValid = True
      ret.pv5VehicleTbtMonoTime = self._display_tbt_time
    elif self._display_tbt_sample is not None:
      self._display_tbt_sample = None
      self._display_tbt_time = 0

  def _clear_camera_line(self):
    self._camera_line_time = 0
    self._camera_line_count = None
    self._camera_line_counter = None

  def _observe_camera_line(self, data, timestamp):
    if len(data) != 16 or not _checksum_valid(CAMERA_LINE_COUNT_ADDRESS, data) or (data[4] & 7) == 7:
      self._clear_camera_line()
      return
    # Require a fresh pair of contiguous observations, including across update calls.
    contiguous = (self._camera_line_counter is not None and data[2] == (self._camera_line_counter + 1) % 256
                  and 0 < timestamp - self._camera_line_time <= CAMERA_LINE_COUNT_MAX_AGE_NS)
    self._camera_line_time = timestamp
    self._camera_line_counter = data[2]
    self._camera_line_count = (data[4] & 7) if contiguous else None

  def update(self, can_packets, pt_parser, ret):
    if not can_packets:
      # Preserve the original actuation-linked freshness contract. The
      # independent display cache below may retain a sample until its own TTL.
      self._sample = None
    newest = None
    for timestamp, frames in can_packets or ():
      if timestamp <= 0 or timestamp < self._last_batch_time:
        self._sample = None
        self._last_batch_time = 0
        self._clear_display()
        self._publish_display(0, ret)
        return
      self._last_batch_time = timestamp
      for address, data, bus in frames:
        if address == TBT_ADDRESS and bus == pt_parser.bus:
          # Existing consumers keep their original newest-only/current-batch
          # behavior. The display cache below processes each verified event.
          state = _decode_pv5_oem_navi_state(data, _road_class(pt_parser, timestamp))
          newest = timestamp, data, state
          if state is _CLEAR_TBT:
            self._display_tbt_sample = None
            self._display_tbt_time = 0
          elif state is not None:
            self._display_tbt_sample = state
            self._display_tbt_time = timestamp
        elif address == POSITION_ADDRESS and bus == pt_parser.bus:
          if len(data) == POSITION_LENGTH and _checksum_valid(POSITION_ADDRESS, data):
            offset = int.from_bytes(data[8:10], "little") & 0x1FFF
            lane_count = (data[14] >> 2) & 0xF
            if offset != 0x1FFF and lane_count in DISPLAY_MAP_LANE_COUNTS:
              self._display_map_count = lane_count
              self._display_map_time = timestamp
            else:
              self._display_map_count = None
              self._display_map_time = 0

          # Bad-length and checksum-invalid position frames are transient
          # corruption: they neither clear nor refresh the last good sample.
        elif address == OEM_LANE_GEOMETRY_ADDRESS and bus == 2:
          lanes = _decode_oem_lane_geometry(data)
          if lanes is None:
            self._oem_lane_counter = self._oem_lane_candidate = None
            self._oem_lane_geometry = None
          else:
            counter = data[2]
            previous = self._oem_lane_candidate
            contiguous = (previous is not None and
                          (counter - self._oem_lane_counter) % 256 == 1 and
                          0 < timestamp - previous[0] <= OEM_LANE_GEOMETRY_PAIR_MAX_GAP_NS)
            self._oem_lane_counter = counter
            self._oem_lane_candidate = (timestamp, lanes)
            if contiguous:
              self._oem_lane_geometry = (timestamp, lanes[0], lanes[1])
            else:
              self._oem_lane_geometry = None
        elif address == CAMERA_LINE_COUNT_ADDRESS and bus == pt_parser.bus + 1:
          self._observe_camera_line(data, timestamp)
        elif (address == 0x206 and bus == 0) or (address == 0x11A and bus == 2):
          self._convenience.observe(address, data, timestamp)
    batch_now = self._last_batch_time
    display_now = max(batch_now, getattr(pt_parser, "_last_update_nanos", 0) or 0)
    if newest is not None:
      self._sample_time, _, state = newest
      self._sample = state if isinstance(state, tuple) else None

    # Keep this deadline and clock identical to the prior actuation-linked
    # path; the longer independent display cache is not an authority source.
    if self._sample is None or not 0 <= batch_now - self._sample_time <= TBT_MAX_AGE_NS:
      self._sample = None
    else:
      turn, distance, next_distance, icon = self._sample
      ret.vehicleNaviTurnInfo = turn
      ret.vehicleNaviTurnDistance = distance
      ret.vehicleNaviTurnNextDistance = next_distance
      ret.vehicleNaviTurnDisplayType = icon
      ret.vehicleNaviTurnMonoTime = self._sample_time
      ret.vehicleNaviTurnValid = True

    self._publish_display(display_now, ret)
    self._convenience.publish(display_now, ret)
