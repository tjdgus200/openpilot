"""Mode 4 PV5 only. Qualify an existing lead0 ACC request, never create a brake profile."""
from openpilot.selfdrive.controls.lib.pv5_far_radar import _at, _bad, _line, _on_path


MIN_STATIONARY_EGO_SPEED_MPS = 5.0  # 18 km/h inclusive at acquisition and on every control tick.


def _conflict(radar, tid):
  # The side lists can change between the 20 Hz solve and a control tick.
  for side in (radar.leadLeft, radar.leadRight):
    if side.status and side.radarTrackId == tid:
      return True
  for group in (radar.leadsLeft, radar.leadsRight, radar.leadsLeft2, radar.leadsRight2, radar.leadsCutIn):
    if any(side.radarTrackId == tid for side in group):
      return True
  return False


def _same_lead(sm, plan, now):
  cs, md, rs = sm['carState'], sm['modelV2'], sm['radarState']
  a, b = rs.leadOne, rs.leadTwo
  tid = plan.fastLeadTrackId
  if (plan.longitudinalControlMode != 4 or not plan.modelPlusReady or not plan.hasLead or not (plan.fastLeadMask & 1)
      or not -4. <= plan.aTarget <= 2.5
      or plan.longitudinalPlanSource != 'lead0' or plan.signalAssistAction or plan.shouldStop or plan.fcw
      or not plan.allowThrottle or not plan.allowBrake or md.action.shouldStop
      or not (a.status and a.radar and 32 <= tid == a.radarTrackId <= 63)
      or not (.5 < a.dRel < 180. and .7 <= a.modelProb <= 1. and a.cutOutConfidence == 0.)
      or not (abs(a.vLead) <= 1.5 and abs(cs.vEgo + a.vRel) <= 1.5 and cs.vEgo >= MIN_STATIONARY_EGO_SPEED_MPS)
      or (b.status and not b.dRel > a.dRel) or rs.leadCutInRisk.status or rs.pv5LeadAmbiguous
      or _bad(rs.radarErrors) or not cs.canValid or cs.canTimeout or cs.gearShifter != 'drive'
      or cs.gasPressed or cs.brakePressed or cs.stockFcw or cs.stockAeb or cs.standstill or cs.cruiseState.standstill
      or cs.leftBlinker or cs.rightBlinker or not abs(cs.steeringAngleDeg) <= 5.
      or cs.brakeHoldActive or cs.parkingBrake or cs.softHoldActive or cs.carrotCruise
      or sm['selfdriveState'].experimentalMode or not sm['selfdriveState'].active
      or md.meta.laneChangeState != 'off' or md.meta.desire != 'none'
      or not 0 < rs.mdMonoTime <= sm.logMonoTime['radarState'] <= now <= rs.mdMonoTime + 200_000_000
      or not 0 < md.timestampEof <= sm.logMonoTime['modelV2'] <= now <= md.timestampEof + 180_000_000
      or not len(md.leadsV3) or _conflict(rs, tid)):
    return False
  vision = md.leadsV3[0]
  # Independent camera position AND ground speed. A stationary roadside echo
  # can line up with a moving car in range alone. Radar is left-positive.
  return (len(vision.x) > 0 and len(vision.y) > 0 and len(vision.v) > 0 and .7 <= vision.prob <= 1.
          and abs(vision.v[0]) <= 4. and abs(vision.v[0] - a.vLead) <= 4.
          and abs(vision.x[0] - 1.52 - a.dRel) <= min(10., max(2., .1 * a.dRel))
          and abs(vision.y[0] + a.yRel) <= 1.25)


def stationary_request(sm, plan, now):
  """Recheck the primary lead qualified by this solve at the control tick."""
  distance = getattr(plan, 'modelPlusStationaryDistance', 0.)
  rt = plan.liveTracksMonoTime
  stamp = sm.logMonoTime['longitudinalPlan']
  if not (.5 < distance < 180. and -4. <= plan.aTarget < 0.
          and 0 < plan.deprecated.radarStateMonoTime <= rt <= stamp <= now <= rt + 150_000_000
          and plan.deprecated.radarStateMonoTime <= sm.logMonoTime['radarState']
          and _same_lead(sm, plan, now)):
    return False
  lead = sm['radarState'].leadOne
  return abs(lead.dRel - distance) <= 1. + abs(lead.vRel) * .15


class StationaryLead:
  """Per-solve observation history, never a cache of deceleration requests."""
  def __init__(self):
    self.reset()

  def reset(self):
    self.last = None
    self.frames = 0
    self.since = 0

  def _measurement(self, sm, plan, carrot, now):
    rt = plan.liveTracksMonoTime
    if (not all(sm.valid[k] and sm.alive[k] and 0 < sm.logMonoTime[k] <= now <= sm.logMonoTime[k]+150_000_000
                for k in ('liveTracks', 'radarState', 'modelV2', 'carState', 'carControl', 'controlsState', 'selfdriveState'))
        or not sm['carControl'].longActive or sm['controlsState'].longControlState != 'pid'
        or sm['controlsState'].forceDecel or carrot.prepare_control_active or carrot.lane_change_active
        or carrot.atc_active or carrot.soft_hold_active or not 0. < sm['carState'].vCruise < 255.
        or rt != sm.logMonoTime['liveTracks'] or plan.modelMonoTime != sm.logMonoTime['modelV2']
        or not 0 < plan.deprecated.radarStateMonoTime == sm.logMonoTime['radarState'] <= rt
        or not _same_lead(sm, plan, now)):
      return None
    tracks, md, lead = sm['liveTracks'], sm['modelV2'], sm['radarState'].leadOne
    points = [p for p in tracks.points if p.trackId == plan.fastLeadTrackId]
    if len(points) != 1 or _bad(tracks.errors):
      return None
    p = points[0]
    if (p.radarSource != 'frontRadar' or not p.measured or p.trackState != 2
        or p.pv5Substate != 3 or p.pv5MissCount or p.pv5InMyLane != 2
        or not 0 < tracks.pv5FrontScanMonoTime <= p.pv5InMyLaneMonoTime <= rt
        or rt - tracks.pv5FrontScanMonoTime >= 50_000_000 or now - tracks.pv5FrontScanMonoTime > 150_000_000
        or not abs(p.vRel - lead.vRel) <= .01 or not abs(p.yRel - lead.yRel) <= .5
        or not abs(p.dRel - lead.dRel) <= .2 + abs(lead.vRel)*.1):
      return None
    # Overlay dRel already includes the car's front sensor delay. Align the
    # measured point to the camera for the existing lane and path checks.
    dt = (md.timestampEof - rt) * 1e-9
    d, y = lead.dRel + lead.vRel * dt, p.yRel + p.yvRel * dt
    path = _line(md.position)
    if not (abs(dt) <= .1 and abs(_at(path, d) + y) <= .8 and _on_path(md, path, d, y)):
      return None
    return p.trackId, p.pv5InMyLaneMonoTime, md.timestampEof, md.frameId, p.dRel, p.vRel, p.yRel

  def publish(self, sm, plan, carrot, now):
    plan.modelPlusStationaryDistance = 0.
    point = self._measurement(sm, plan, carrot, now)
    if point is None:
      self.reset()
      return
    tid, stamp, eof, frame, d, v, y = point
    if self.last is not None:
      prev, ts, camera, fid, dist, speed, lateral = self.last
      dt = (stamp - ts) * 1e-9
      if not (tid == prev and .025 <= dt <= .1 and 0 < eof-camera <= 100_000_000 and frame == fid+1
              and abs(d-dist-speed*dt) <= 1. and abs(v-speed) <= 1.5 and abs(y-lateral) <= .5):
        self.reset()
    if self.last is None:
      self.since = stamp
    self.last = point
    self.frames += 1
    if self.frames >= 3 and stamp - self.since >= 100_000_000 and plan.aTarget < 0.:
      plan.modelPlusStationaryDistance = sm['radarState'].leadOne.dRel
