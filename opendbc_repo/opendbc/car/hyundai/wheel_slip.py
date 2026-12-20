"""Read-only PV5 wheel-speed spread advisory from original CAN observations."""

import math

from opendbc.car import structs

ESP_STATUS = 0x60
WHEEL_SPEEDS = 0xA0
ACCELERATOR = 0x35
TCS = 0x175
MAX_SOURCE_AGE_NS = 40_000_000
MAX_SAMPLE_GAP_NS = 30_000_000
REARM_NS = 1_000_000_000

WHEEL_SIGNALS = ("WHEEL_SPEED_1", "WHEEL_SPEED_2", "WHEEL_SPEED_3", "WHEEL_SPEED_4")


def _fresh_payload(parser, address, now_ns):
  state = parser.message_states.get(address)
  if state is None or state.ignore_checksum or not state.timestamps:
    return None

  stamp = state.timestamps[-1]
  payload = parser.dat.get(address)
  if (payload is None or len(payload) != state.size or stamp <= 0 or
      state.last_invalid_nanos >= stamp or not 0 <= now_ns - stamp <= MAX_SOURCE_AGE_NS):
    return None
  return payload


class Pv5WheelSlip:
  def __init__(self):
    self.episode = 0
    self._latched = False
    self._active = False
    self._sample_ns = 0
    self._previous_qualified = False
    self._clear_since_ns = 0

  def _observe(self, now_ns, known, driving, qualified):
    gap = now_ns - self._sample_ns
    self._sample_ns = now_ns
    if not known or not 0 < gap <= MAX_SAMPLE_GAP_NS:
      self._previous_qualified = False
      self._clear_since_ns = 0
      self._active = False
    if not known or gap <= 0:
      # Missing or reversed samples break timing evidence without rearming a
      # warning. A continuing episode must not chime again on recovery.
      return False

    if qualified:
      self._clear_since_ns = 0
      if self._previous_qualified and not self._latched:
        self._latched = True
        self.episode = (self.episode % 0xFFFFFFFF) + 1
      self._active = self._latched
    else:
      if self._clear_since_ns == 0:
        self._clear_since_ns = now_ns
      if now_ns - self._clear_since_ns >= REARM_NS:
        self._latched = False
        self._active = False
    self._previous_qualified = qualified
    self._active = self._active and driving
    return self._active

  def update(self, parser, car_state):
    now_ns = parser._last_update_nanos
    gear = car_state.gearShifter
    driving = gear == structs.CarState.GearShifter.drive
    if (parser.bus != 0 or not car_state.canValid or car_state.canTimeout or
        gear == structs.CarState.GearShifter.unknown or not math.isfinite(car_state.vEgo)):
      return self._observe(now_ns, False, driving, False)

    # Use parser-accepted original payloads. Hyundai CAN-FD DBC CHECKSUM
    # validates these frames on receipt, so no second CRC pass is needed here.
    status = _fresh_payload(parser, ESP_STATUS, now_ns)
    if (status is None or len(status) != 32 or
        _fresh_payload(parser, WHEEL_SPEEDS, now_ns) is None or
        _fresh_payload(parser, ACCELERATOR, now_ns) is None or
        _fresh_payload(parser, TCS, now_ns) is None):
      return self._observe(now_ns, False, driving, False)

    wheels = tuple(parser.vl[WHEEL_SPEEDS][signal] for signal in WHEEL_SIGNALS)
    if not all(math.isfinite(speed) and speed >= 0 for speed in wheels):
      return self._observe(now_ns, False, driving, False)

    # The two raw bits correlate with the observed slip events. Their OEM
    # meaning is unconfirmed. Compare in DBC km/h to keep 20.0 exactly clear.
    qualified = (driving and car_state.vEgo >= 2.0 and car_state.gasPressed and not car_state.brakePressed and
                 bool(status[8] & status[12] & 1) and max(wheels) - min(wheels) > 20.0)
    return self._observe(now_ns, True, driving, qualified)
