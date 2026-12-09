"""Read-only observation of the PV5 ECAN turn-by-turn message."""

from opendbc.car.hyundai.hyundaicanfd import hkg_can_fd_checksum

TBT_ADDRESS = 0x2A3
TBT_MAX_AGE_NS = 2_000_000_000
HDA_ADDRESS = 0x364
HDA_MESSAGE = "CANFD_HDA_INFO_364"
HDA_MAX_AGE_NS = 1_000_000_000
CONTROLLED_ACCESS_LINK_CLASSES = (1, 2, 3)  # Freeway, IC, JC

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


def decode_pv5_oem_navi(data, link_class=None):
  if (len(data) != 24 or any(data[3:8]) or any(data[22:24]) or
      data[9:11] == b"\xff\xff" or not _checksum_valid(TBT_ADDRESS, data)):
    return None

  turn = _decode_turn(data, link_class)
  distance = _decode_distance(int.from_bytes(data[12:14], "little"), data[14] & 0xF, data[15] >> 4)
  if turn is None or distance is None:
    return None

  next_distance = _decode_distance(int.from_bytes(data[20:22], "little"), data[17] >> 4, data[17] & 0xF)
  return turn, distance, next_distance or 0, data[8]


def _road_class(pt_parser, timestamp):
  stamp = pt_parser.ts_nanos.get(HDA_MESSAGE, {}).get("LinkClass", 0)
  data = pt_parser.dat.get(HDA_ADDRESS, b"")
  if stamp > 0 and 0 <= timestamp - stamp <= HDA_MAX_AGE_NS and len(data) == 16 and _checksum_valid(HDA_ADDRESS, data):
    return data[8] & 7
  return None


class Pv5OemNavi:
  def __init__(self):
    self._last_batch_time = 0
    self._sample_time = 0
    self._sample = None

  def update(self, can_packets, pt_parser, ret):
    if not can_packets:
      self._sample = None
      return

    newest = None
    for timestamp, frames in can_packets:
      if timestamp <= 0 or timestamp < self._last_batch_time:
        self._sample = None
        self._last_batch_time = 0
        return
      self._last_batch_time = timestamp
      for address, data, bus in frames:
        if address == TBT_ADDRESS and bus == pt_parser.bus:
          newest = timestamp, data

    now = self._last_batch_time
    if newest is not None:
      self._sample_time, data = newest
      self._sample = decode_pv5_oem_navi(data, _road_class(pt_parser, self._sample_time))

    if self._sample is None or not 0 <= now - self._sample_time <= TBT_MAX_AGE_NS:
      return

    turn, distance, next_distance, icon = self._sample
    ret.vehicleNaviTurnInfo = turn
    ret.vehicleNaviTurnDistance = distance
    ret.vehicleNaviTurnNextDistance = next_distance
    ret.vehicleNaviTurnDisplayType = icon
    ret.vehicleNaviTurnMonoTime = self._sample_time
    ret.vehicleNaviTurnValid = True
