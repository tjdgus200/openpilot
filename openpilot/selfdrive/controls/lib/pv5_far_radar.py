"""PV5 opt-in approach preview for Carrot ACC. No lead, stop, resume or CAN writes."""
import math
from bisect import bisect_left
from typing import NamedTuple


def create_far_radar(cp, params, *, plus=False):
  if (getattr(cp, 'carFingerprint', None) == 'KIA_PV5' and getattr(cp, 'brand', None) == 'hyundai'
      and getattr(cp, 'openpilotLongitudinalControl', False)
      and not (getattr(cp, 'notCar', True) or getattr(cp, 'passive', True) or getattr(cp, 'radarUnavailable', True))
      and (plus or (params.get_bool('Pv5LongitudinalAssist') and params.get_bool('Pv5FarRadarApproach')))
      and params.get_int('EnableRadarTracks') in (1, 2, 3)
      and 0 <= getattr(cp, 'radarDelay', math.nan) <= .1):
    return FarRadarApproach(cp.radarDelay, plus=plus)
  return None


class _Echo(NamedTuple):
  slot: int
  stamp: int
  d: float
  y: float
  closing: float
  corner: tuple | None
  matched: bool
  visual_x: float
  confirmed_state: bool


def _line(line):
  x, y = tuple(line.x), tuple(line.y)
  if (len(x) != len(y) or len(x) < 3 or not all(map(math.isfinite, (*x, *y)))
      or any(a >= b for a, b in zip(x, x[1:]))):
    return None
  return x, y


def _at(line, d):
  if not line or not line[0][0] <= d <= line[0][-1]:
    return math.nan
  x, y = line
  i = max(1, bisect_left(x, d))
  return y[i-1] + (y[i]-y[i-1]) * (d-x[i-1]) / (x[i]-x[i-1])


def _on_path(md, path, d, y):
  if min(len(md.laneLines), len(md.laneLineProbs), len(md.laneLineStds)) < 3:
    return False
  for i in (1, 2):
    if not (.90 <= md.laneLineProbs[i] <= 1 and 0 <= md.laneLineStds[i] <= .25):
      return False
  left, right = _line(md.laneLines[1]), _line(md.laneLines[2])
  margin = .3 + 2 * max(md.laneLineStds[1], md.laneLineStds[2])
  for distance in (10., 30., d):
    lo, hi = _at(left, distance), _at(right, distance)
    pos = _at(path, distance)
    if not (2.5 <= hi-lo <= 4.3 and lo+margin <= pos <= hi-margin and abs(pos-(lo+hi)/2) <= 1):
      return False
  return lo+margin <= -y <= hi-margin and abs(-y-(lo+hi)/2) <= 1


def _bad(errors):
  return errors.canError or errors.radarFault or errors.wrongConfig or errors.radarUnavailableTemporary


def moving_vision_min(distance):
  """Mode 4 trial knots in radar metres. Never extrapolate a lower score."""
  if not 80. <= distance <= 409.55:
    return .40
  if distance < 100.:
    return (120. - distance) / 100.
  return max(.10, (180. - distance) / 400.)


def _can_acquire(e, v, plus):
  # Only a camera-matched, confirmed moving front track may start inside 120 m.
  return e.d >= 120. or (plus and e.d >= 100. and e.matched and e.confirmed_state and v-e.closing > 1.5)


def _echo(md, tracks, rt, v, delay, plus):
  path = _line(md.position)
  if not path:
    return None
  fronts, corners = [], []
  for p in tracks.points:
    if not p.measured or p.radarSource == 'scc':
      continue
    if not all(map(math.isfinite, (p.dRel, p.vRel, p.yRel, p.yvRel))):
      return None
    front = p.radarSource == 'frontRadar'
    dt = (md.timestampEof-rt)*1e-9 + (delay if front else .05)
    d, y = p.dRel+p.vRel*dt, p.yRel+p.yvRel*dt
    offset = _at(path, d) + y  # model is right-positive, radar is left-positive
    # Only mode 4 scans the entire available path. Keep mode 1 at 160 m + 12 m for conflicts.
    # _at rejects out-of-range points without extrapolating the model path.
    if d > .5 and (plus or d <= 172.) and abs(offset) <= 1.6:
      (fronts if front else corners).append((p, d, y, offset))
  if not fronts:
    return None
  fronts.sort(key=lambda x: x[1])
  p, d, y, offset = fronts[0]
  stamp = p.pv5InMyLaneMonoTime
  speed = v+p.vRel
  # Fresh measured PV5 points already passed VALID_CNT > 10 or
  # (VALID == 2 and VALID_CNT > 0) in the receiver. IN_MYLANE is separate.
  # Start tracking immediately. Tentative states cannot trigger deceleration.
  quality = p.trackState == 2 and p.pv5Substate == 3
  if (d < 80 or (not plus and d > 160.) or abs(offset) > .8
      or (not plus and (abs(speed) > 1.5 or not quality))
      or (plus and (speed < -1.5 or p.vRel > -2. or p.pv5Substate == 255))
      or not 32 <= p.trackId <= 63
      or p.pv5MissCount != 0 or p.pv5InMyLane not in (1, 2)
      or not 0 < tracks.pv5FrontScanMonoTime <= stamp <= rt
      or stamp-tracks.pv5FrontScanMonoTime >= 50_000_000 or rt-stamp >= 50_000_000
      or (len(fronts) > 1 and fronts[1][1] <= d+12) or not _on_path(md, path, d, y)):
    return None
  pair = None
  for c, cd, cy, _ in corners:
    if cd > d+12:
      continue
    if (pair or not c.trackId or str(c.radarSource) not in ('corner180', 'corner235', 'corner430')
        or abs(cd-d) > 3 or abs(cy-y) > .75 or abs(c.vRel-p.vRel) > 2):
      return None
    pair = (str(c.radarSource), c.trackId, c.dRel)
  a = md.leadsV3[0]
  if not (len(a.x) and len(a.y) and len(a.v)) or not all(map(math.isfinite, (a.x[0], a.y[0], a.v[0]))):
    return None
  x = a.x[0]-1.52
  # Use radar range projected to this image, never the camera's own range
  # estimate to lower its required probability. Preserve the .10 veto below:
  # a sub-threshold vision candidate must not become a blind corner match.
  matched = a.prob >= (moving_vision_min(d) if plus and speed > 1.5 else .10)
  if matched and plus and speed > 1.5 and a.v[0] <= 1.5:
    return None
  if matched and ((not plus and abs(a.v[0]) > 4) or abs(x-d) > min(.10*d, 10.) or abs(a.y[0]+y) > 1.25 or abs(a.v[0]-speed) > 4):
    return None
  # Never turn an isolated stationary return into a constraint. Lane bits
  # alone also occur on empty roads. Blind acquisition needs a second sensor.
  if not matched and any(a.prob >= .10 for a in md.leadsV3):
    return None
  return _Echo(p.trackId, stamp, d, y, -p.vRel, pair, matched, x, quality)


def _continuous(p, e, md, scan, previous_mt, previous_frame, previous_scan, *, first_overlay=False):
  dt = (md.timestampEof-previous_mt)*1e-9
  next_frame = md.frameId == previous_frame+1 and 0 < dt <= .09
  # On the clock switch a NEW radar scan can arrive before the next camera
  # frame. Both ranges are projected to the same EOF. No camera time accrues.
  same_frame = first_overlay and dt == 0 and md.frameId == previous_frame and e.visual_x == p.visual_x
  return (p.slot == e.slot and (next_frame or same_frame)
          and 0 < e.stamp-p.stamp <= 100_000_000 and scan > previous_scan
          and abs(e.d-p.d+p.closing*dt) <= 1 and abs(e.y-p.y) <= .6 and abs(e.closing-p.closing) <= 1.5
          and not (p.matched and e.matched and abs((e.visual_x-p.visual_x)-(e.d-p.d)) > 2))


class FarRadarApproach:
  def __init__(self, delay, *, plus=False):
    self.plus = plus
    self.delay = delay
    self.reset()

  def reset(self):
    self.last_call = 0
    self.vision_handoff = 0
    self.ceiling = None
    self._forget_target()

  def _forget_target(self):
    self.previous = None
    self.matched_frames = 0
    self.quality_since = 0
    self.weak_since = 0
    self.moving_stamp = 0
    self.short_acquisition = False
    self.pair_start = 0

  def _confirmed(self, md, tracks, rt, v, *, cut_in=False):
    e = _echo(md, tracks, rt, v, self.delay, self.plus)
    if e is None:
      self._forget_target()
      return False

    mt = md.timestampEof
    p = self.previous
    if self.plus and v-e.closing > 1.5 and (cut_in or sum(point.trackId == e.slot for point in tracks.points) != 1):
      self._forget_target()
      return False
    if p is not None and not _continuous(p, e, md, tracks.pv5FrontScanMonoTime, self.mt, self.frame, self.scan):
      self._forget_target()
    if self.previous is None:
      if not _can_acquire(e, v, self.plus):
        return False
      self.start = mt
      self.short_acquisition = e.d < 120.
    elif self.short_acquisition and not (e.matched and e.confirmed_state and v-e.closing > 1.5):
      # Do not turn a newly admitted moving return into a stationary or
      # camera-blind acquisition inside the original 120 m boundary.
      self._forget_target()
      return False

    self.matched_frames = self.matched_frames+1 if e.matched else 0
    self.quality_since = (self.quality_since or mt) if e.confirmed_state else 0
    self.weak_since = (self.weak_since or mt) if e.matched else 0
    # A late radar scan cannot borrow elapsed camera time on a moving match.
    moving_match = self.plus and v-e.closing > 1.5 and e.matched and e.confirmed_state
    self.moving_stamp = (self.moving_stamp or e.stamp) if moving_match else 0
    # Corner points can be carried across front scans. Require a distinct,
    # contracting raw range with consistent displacement on EVERY update.
    # RadarPoint has no individual corner timestamp, so this remains a proxy.
    if e.corner is None:
      self.pair_start = 0
    elif (self.previous is None or not p.corner or p.corner[:2] != e.corner[:2]
          or not .5*(p.d-e.d) <= p.corner[2]-e.corner[2] <= 1.5*(p.d-e.d)
          or p.corner[2]-e.corner[2] < .1):
      self.pair_start = mt
    self.previous, self.mt, self.frame, self.scan = e, mt, md.frameId, tracks.pv5FrontScanMonoTime
    supported = self.matched_frames >= 3 or (self.pair_start > 0 and mt-self.pair_start >= 500_000_000)
    return mt-self.start >= 500_000_000 and supported and (not self.plus or e.confirmed_state)

  def brake_supported(self, mt):
    # Positive headroom first. Actual preview slowing requires a full 0.5 s
    # of high-quality front measurements AND continuous corroboration.
    corner = self.pair_start and mt-self.pair_start >= 500_000_000
    weak = self.weak_since and mt-self.weak_since >= 500_000_000
    if self.moving_stamp and self.previous.stamp-self.moving_stamp < 500_000_000:
      weak = False
    return bool(self.quality_since and mt-self.quality_since >= 500_000_000 and (corner or weak))

  def _approach_target(self, mt):
    if not self.brake_supported(mt):
      return 0.
    e = self.previous
    # Constant lead speed, distance budget ending 5.5 m short of the target.
    # This is only an early, bounded trim, never a stopping controller.
    return -min(.5, e.closing**2 / (2.*(e.d-5.5)))

  def limit(self, sm, now, base):
    """Limit only positive MPC headroom, before the normal continuity constraint."""
    cs, md, rs, tracks = sm['carState'], sm['modelV2'], sm['radarState'], sm['liveTracks']
    rt, mt = sm.logMonoTime['liveTracks'], md.timestampEof
    services = ('modelV2', 'liveTracks', 'carState', 'carControl', 'controlsState', 'selfdriveState', 'radarState')
    if (not all(sm.valid[k] and sm.alive[k] and 0 < sm.logMonoTime[k] <= now <= sm.logMonoTime[k]+150_000_000 for k in services)
        or not 0 < mt <= sm.logMonoTime['modelV2'] <= mt+150_000_000 or now-mt > 180_000_000
        or not 0 < rs.mdMonoTime <= sm.logMonoTime['radarState'] or now-rs.mdMonoTime > 200_000_000
        or abs(mt-rt) > 100_000_000 or not 0 < tracks.pv5FrontScanMonoTime <= rt
        or now-tracks.pv5FrontScanMonoTime > 150_000_000
        or not (cs.canValid and sm['carControl'].longActive and sm['selfdriveState'].enabled)
        or cs.canTimeout or cs.standstill or cs.cruiseState.standstill or cs.brakePressed or cs.gasPressed
        or cs.softHoldActive or cs.brakeHoldActive or cs.parkingBrake or cs.stockAeb or cs.stockFcw
        or cs.leftBlinker or cs.rightBlinker or cs.carrotCruise or cs.gearShifter != 'drive'
        or sm['selfdriveState'].experimentalMode or sm['controlsState'].longControlState != 'pid'
        or sm['controlsState'].forceDecel or md.meta.hardBrakePredicted or md.meta.desire != 'none'
        or md.meta.laneChangeState != 'off' or rs.leadOne.status or rs.leadTwo.status or rs.pv5LeadAmbiguous
        or _bad(tracks.errors) or _bad(rs.radarErrors) or len(md.leadsV3) < 3
        or not all(0 <= a.prob <= 1 for a in md.leadsV3) or not abs(cs.steeringAngleDeg) <= 5
        or not all(map(math.isfinite, (base, cs.vEgo, md.action.desiredAcceleration))) or cs.vEgo < 10 or base <= 0
        or (self.last_call and not 0 < now-self.last_call <= 120_000_000)):
      self.reset()
      return base
    # Lose the target immediately, unwind only the scalar headroom restriction
    # on ordinary loss of evidence. Driver, lead and fault handoffs above win.
    step = min((now-self.last_call)*1e-9, .05)
    self.last_call = now
    # A vision veto may bridge an existing observation, never a signed command.
    # All other planner, driver and sensor resets clear this one-frame marker.
    self.vision_handoff = 0
    if any(a.prob >= .40 for a in md.leadsV3):
      if self.plus:
        self.vision_handoff = mt
      self._forget_target()
      confirmed = False
    else:
      cut_in = self.plus and getattr(getattr(rs, 'leadCutInRisk', None), 'status', False)
      confirmed = self._confirmed(md, tracks, rt, cs.vEgo, cut_in=cut_in)
    if confirmed:
      previous = base if self.ceiling is None else min(base, self.ceiling)
      if self.plus:
        target = self._approach_target(mt)
        if self.ceiling is None:
          previous = min(base, max(0., md.action.desiredAcceleration))
        self.ceiling = max(previous-step, min(previous+step, target))
        if target == 0.:
          self.ceiling = max(0., self.ceiling)
      else:
        self.ceiling = max(0., previous-step)
    elif self.ceiling is not None:
      self.ceiling += step
      if self.plus:
        # Loss of corroboration ends signed braking immediately. Recover
        # positive headroom progressively, without retaining a stale echo.
        self.ceiling = max(0., self.ceiling)
      if self.ceiling >= base-1e-9:
        self.ceiling = None
    # Only mode 4 publishes the signed limit separately to the native selector.
    return base if self.ceiling is None else min(base, max(0., self.ceiling))
