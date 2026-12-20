"""One advisory check at the start of a PV5 drive. No control inputs or automatic tuning."""
from collections import deque
from statistics import median

from openpilot.common.pv5_lane_mount import RIGHT_M, corrected_geometry

SIDE_LIMIT = .20
WIDTH_LIMIT = .30
WINDOW_NS = 5_000_000_000
MAX_SPAN_NS = 15_000_000_000
STARTUP_NS = 300_000_000_000


class LaneStartupCheck:
  def __init__(self):
    self.start = None
    self.done = False
    self.history = deque(maxlen=12)
    self.samples = deque(maxlen=128)
    self.last_frame = 0
    self.last_pair = 0

  def observe(self, now, cs, model, *, car_valid, model_valid):
    # All timestamps here are BOOTTIME. Model receipt and carState publication
    # are independently checked in the caller's monotonic time domain.
    if self.done:
      return False
    if self.start is not None and not 0 <= now - self.start <= STARTUP_NS:
      self.done = True
      return False
    if not car_valid or cs.gearShifter != 'drive' or not cs.canValid or cs.canTimeout:
      self.samples.clear()
      self.history.clear()
      return False
    if self.start is None:
      if not 1. <= cs.vEgo < 100.:
        return False
      self.start = now
    if (not 30 / 3.6 <= cs.vEgo < 100. or cs.leftBlinker or cs.rightBlinker
        or not abs(cs.steeringAngleDeg) <= 8. or not model_valid or not corrected_geometry(model)):
      self.history.clear()
      return False

    geo = cs.pv5OemLaneGeometry
    stamp = geo.monoTime
    left, right = geo.left, geo.right
    if (not stamp or not 0 <= now - stamp <= 200_000_000 or left.quality != 3 or right.quality != 3
        or not left.position < -.6 or not right.position > .6 or not 2.5 <= right.position - left.position <= 4.6
        or (self.history and stamp < self.history[-1][0])):
      self.history.clear()
      return False
    if not self.history or stamp > self.history[-1][0]:
      self.history.append((stamp, left.position, right.position))
    t = model.timestampEof
    if not t or t <= self.last_frame or not 0 <= now - t <= 200_000_000:
      return False
    self.last_frame = t
    if model.meta.laneChangeState != 'off' or model.meta.desire != 'none':
      return False
    lines, probs = model.laneLines, model.laneLineProbs
    if (len(lines) != 4 or len(probs) != 4 or not all(.8 <= probs[i] <= 1. and
        len(lines[i].y) and len(lines[i].x) and lines[i].x[0] == 0 for i in (1, 2))):
      return False
    ml, mr = lines[1].y[0] + RIGHT_M, lines[2].y[0] + RIGHT_M
    if not (ml < 0 < mr and 1.8 <= mr - ml <= 5.5):
      return False
    for can_t, ol, oright in reversed(self.history):
      if can_t <= t:
        if can_t <= self.last_pair or t - can_t > 65_000_000:
          return False
        self.last_pair = can_t
        return self.add_pair(t, ml - ol, mr - oright)
    return False

  def add_pair(self, t, left_error, right_error):
    if self.done:
      return False
    q = self.samples
    # Only valid, distinct observations count. Allow gaps in lane markings,
    # but never combine evidence from widely separated parts of the drive.
    if q and t <= q[-1][0]:
      q.clear()
    while q and t - q[0][0] > MAX_SPAN_NS:
      q.popleft()
    q.append((t, left_error, right_error, right_error - left_error))
    if len(q) < 60 or t - q[0][0] < WINDOW_NS:
      return False
    self.done = True
    return any(abs(median(row[i] for row in q)) > limit
               for i, limit in enumerate((SIDE_LIMIT, SIDE_LIMIT, WIDTH_LIMIT), start=1))
