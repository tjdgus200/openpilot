"""PV5 display/audio only. Never changes the target, limits or engagement."""
from collections import deque
import math

from openpilot.common.pv5_lane_mount import body_offset

# Trial thresholds, not calibrated tire clearance or a guaranteed warning time.
NEAR_M = 1.08  # Same current-line proximity reference as controls/lib/ldw.py.
LOOKAHEAD_S = .75
MAX_AGE_NS = 200_000_000


class SteeringRisk:
  def __init__(self, limit):
    self.limit = limit
    self.history = deque(maxlen=5)
    self.side = 0
    self.until = 0
    self.over_since = 0
    self.last_now = 0
    self.last_eof = 0
    self.last_frame = -1

  def clear(self):
    self.history.clear()
    self.until = self.side = self.over_since = 0
    return False

  def update(self, sm, cs, valid, car_stamp, now, boot):
    """now is monotonic publication time, boot is the camera EOF clock."""
    previous, self.last_now = self.last_now, now
    if previous and not 0 < now - previous <= MAX_AGE_NS:
      self.clear()
    cc = sm['carControl']
    if not (valid and 0 < car_stamp <= now <= car_stamp + MAX_AGE_NS and cc.latActive
            and cs.canValid and not cs.canTimeout and cs.gearShifter == 'drive'
            and not cs.standstill and 0 < cs.vEgo < 100. and not cs.steeringPressed
            and not cs.steerFaultTemporary and not cs.steerFaultPermanent
            and not cs.leftBlinker and not cs.rightBlinker):
      return self.clear()
    for service in ('carControl', 'carOutput', 'modelV2'):
      stamp = sm.logMonoTime[service]
      if not (sm.alive[service] and sm.valid[service] and 0 < stamp <= now <= stamp + MAX_AGE_NS):
        return self.clear()

    md = sm['modelV2']
    eof = md.timestampEof
    if not (0 < eof <= boot <= eof + MAX_AGE_NS and md.meta.laneChangeState == 'off' and md.meta.desire == 'none'):
      return self.clear()
    req, out, actual = cc.actuators.steeringAngleDeg, sm['carOutput'].actuatorsOutput.steeringAngleDeg, cs.steeringAngleDeg
    if not all(map(math.isfinite, (req, out, actual))):
      return self.clear()
    # Positive wheel angle turns left. A shortfall there threatens the RIGHT line
    # (positive model y). Do not treat unwinding or opposite commands as buildup.
    side = 1 if req > 0 else -1
    gap = side * (req - actual)
    if side != self.side:
      self.clear()
      self.side = side
    pinned = (abs(req) >= self.limit and abs(side * out - self.limit) <= .5 and abs(side * actual - self.limit) <= 3.)
    lagging = side * out >= 0 and gap > 3. and side * (req - out) > 3.
    if not (pinned or lagging):
      return self.clear()

    # In a poorly marked turn the model may have no usable outside line.
    # Warn about sustained unmet angle demand, never infer a crossing from it.
    over = (abs(req) > self.limit + 3. and .5 * self.limit <= side * out <= self.limit + .5
            and side * actual >= 0. and gap > 15. and lagging)
    if not over:
      self.over_since = 0
    if eof == self.last_eof and md.frameId == self.last_frame:
      return now < self.until
    if eof <= self.last_eof or (md.frameId <= self.last_frame and eof - self.last_eof <= MAX_AGE_NS):
      return self.clear()
    if eof - self.last_eof > 120_000_000:
      self.clear()
      self.side = side
    self.last_eof, self.last_frame = eof, md.frameId
    i = 2 if side > 0 else 1
    if len(md.laneLineProbs) != 4 or not 0. <= md.laneLineProbs[i] <= 1.:
      return self.clear()
    if md.laneLineProbs[i] < .7:
      self.history.clear()
      if not over:
        return self.clear()
      if not self.over_since:
        self.over_since = now
      if now - self.over_since >= 200_000_000:
        self.until = now + 120_000_000
      return now < self.until
    self.over_since = 0
    if len(md.laneLines) != 4:
      return self.clear()
    line = md.laneLines[i]
    if not (len(line.x) and len(line.y) and line.x[0] == 0.):
      return self.clear()
    distance = side * (line.y[0] + body_offset(md, .04))
    if not .4 <= distance <= 2.5:
      return self.clear()

    q = self.history
    if q and abs(distance - q[-1][1]) > .15:
      self.clear()
      self.side = side
    q.append((eof, distance))
    if len(q) >= 3:
      dt = (eof - q[0][0]) * 1e-9
      closing = (q[0][1] - distance) / dt
      approaching = (dt >= .09 and distance <= 1.45 and .2 <= closing <= 2.
                     and q[-3][1] > q[-2][1] > distance and distance - LOOKAHEAD_S * closing <= NEAR_M)
      at_edge = max(distance, q[-2][1], q[-3][1]) <= NEAR_M and closing >= 0.
      if approaching or at_edge:
        self.until = now + 250_000_000
    return now < self.until
