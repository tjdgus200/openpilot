"""Read the PV5 camera's directional code 4 and correlated vibration request."""

from opendbc.car.hyundai.lane_line_time import boot_time_ns


LANE_DISPLAY = 0x161
VIBRATION_REQUEST = 0x162
CAMERA_RX_BUS = 2
ORANGE_WARNING = 4
MAX_AGE_NS = 150_000_000
PAIR_WINDOW_NS = 101_000_000
# Two OEM pulses were separated by up to 262 ms in the reviewed drives.
PULSE_GAP_NS = 300_000_000


def _observation(parser, address, now):
  state = parser.message_states.get(address)
  if (state is None or not state.timestamps or state.ignore_checksum or state.ignore_counter or state.counter_fail
      or len(parser.dat.get(address, b"")) != 32):
    return None
  stamp = state.timestamps[-1]
  if (not 0 < stamp <= parser._last_update_nanos or not 0 <= now - stamp <= MAX_AGE_NS
      or stamp <= state.last_invalid_nanos or (len(state.timestamps) > 1 and state.timestamps[-2] >= stamp)):
    return None
  return stamp, int(parser.vl[address]["COUNTER"]), state.last_invalid_nanos


class Pv5LaneDeparture:
  def __init__(self):
    self._reset()

  def _reset(self):
    self.lane_sample = None
    self.vibration_sample = None
    self.vibrating = False
    self.vibration_onset = 0
    self.lanes = (False, False)
    self.lane_onsets = [0, 0]
    self.last_pulse = [0, 0]

  @staticmethod
  def _continuous(previous, sample, parser, address):
    prev_stamp, prev_counter, _ = previous
    stamp, counter, last_invalid = sample
    if sample == previous:
      return True
    # CANParser may accept a bounded counter error. Require strict continuity
    # for a warning, including when the loop drained more than one frame.
    counters = parser.vl_all[address]["COUNTER"]
    timestamps = parser.message_states[address].timestamps
    if not counters or len(counters) > len(timestamps) or last_invalid >= prev_stamp:
      return False
    first = len(timestamps) - len(counters)
    for i, current in enumerate(counters, first):
      current_stamp = timestamps[i]
      if not 0 < current_stamp - prev_stamp <= MAX_AGE_NS or int(current) != (prev_counter + 1) % 256:
        return False
      prev_stamp, prev_counter = current_stamp, int(current)
    return (prev_stamp, prev_counter) == (stamp, counter)

  def publish(self, parser, ret):
    # Use the existing physical camera parser, never the output/TX cache or
    # the parsers for alternative buses. These messages already have RX roles.
    if parser.bus != CAMERA_RX_BUS or not ret.canValid or ret.canTimeout:
      self._reset()
      return
    now = boot_time_ns()
    lane = _observation(parser, LANE_DISPLAY, now)
    vibration = _observation(parser, VIBRATION_REQUEST, now)
    if lane is None or vibration is None:
      self._reset()
      return
    if ((self.lane_sample is not None and not self._continuous(self.lane_sample, lane, parser, LANE_DISPLAY))
        or (self.vibration_sample is not None and not self._continuous(self.vibration_sample, vibration, parser, VIBRATION_REQUEST))):
      self._reset()
      return

    vibration_values = parser.vl[VIBRATION_REQUEST]
    vibrating = vibration_values["VIBRATE"] == 1
    if self.vibration_sample is not None and vibrating and not self.vibrating:
      self.vibration_onset = vibration[0]
    self.vibrating = vibrating
    self.vibration_sample = vibration

    lane_values = parser.vl[LANE_DISPLAY]
    lanes = (lane_values["LANELINE_LEFT"] == ORANGE_WARNING, lane_values["LANELINE_RIGHT"] == ORANGE_WARNING)
    for side, active in enumerate(lanes):
      if not active:
        self.lane_onsets[side] = 0
      elif self.lane_sample is not None and not self.lanes[side]:
        self.lane_onsets[side] = lane[0]
      last_pulse = self.last_pulse[side]
      ongoing = last_pulse > 0 and now - last_pulse <= PULSE_GAP_NS
      paired = (self.lane_onsets[side] > 0 and self.vibration_onset > 0
                and abs(self.lane_onsets[side] - self.vibration_onset) <= PAIR_WINDOW_NS)
      if active and (ongoing or paired):
        self.last_pulse[side] = lane[0]
      elif not ongoing:
        self.last_pulse[side] = 0
    self.lanes = lanes
    self.lane_sample = lane
    ret.pv5OemLaneDepartureLeft = self.last_pulse[0] > 0
    ret.pv5OemLaneDepartureRight = self.last_pulse[1] > 0
