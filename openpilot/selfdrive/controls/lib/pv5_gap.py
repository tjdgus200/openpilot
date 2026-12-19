"""Mode 4 only. Restrict acceleration for a verified PV5 front radar lead."""
import ctypes
import hashlib
import math
import os
from pathlib import Path
import sys

from openpilot.selfdrive.controls.lib.pv5_far_radar import _bad


def load_profile():
  # Never resolve an environment path, invoke a compiler or download on the car.
  if sys.platform != 'linux' or os.uname().machine != 'aarch64' or sys.byteorder != 'little':
    return None
  path = Path(__file__).resolve().with_name('libpv5_gap.so')
  try:
    if path.is_symlink() or not path.is_file() or path.stat().st_size != 2712:
      return None
    if hashlib.sha256(path.read_bytes()).hexdigest() != '7db3751d780c3ce191b5fe30788925a0a1353af14b0d35819abeff93641bb9bb':
      return None
    profile = ctypes.CDLL(str(path)).pv5_gap_v1
    profile.argtypes = [ctypes.c_double] * 7
    profile.restype = ctypes.c_double
    return profile
  except (OSError, ValueError, AttributeError):
    return None


class GapFollower:
  """No independent lead selection. The same fresh measurement must own the plan."""
  def __init__(self, profile):
    self.profile = profile
    self.reset()

  def reset(self):
    self.last = None
    self.since = 0
    self.ceiling = None
    self.from_far = False

  def step(self, stamp, slot, distance, closing, ego, follow, stop, model, *, far=False):
    # Sensor time, not control ticks. Never count or integrate a held echo twice.
    if (not all(map(math.isfinite, (distance, closing, ego, follow, stop, model)))
        or not 32 <= slot <= 63 or stamp <= 0 or ego < 10. or ego-closing <= 1.5
        or not .3 <= follow <= 10. or not 4. <= stop <= 10. or not .2 < distance <= 409.55):
      self.reset()
      return None
    dt = .05
    if self.last is not None:
      ts, track, d, u = self.last
      dt = (stamp-ts)*1e-9
      if (track != slot or not 0. < dt <= .12 or abs(distance-d+u*dt) > 1. or abs(closing-u) > 1.5):
        self.reset()
        dt = .05
    # Do not acquire an opening lead, a cut-in already inside the selected
    # headway, or a nearly matched lead on the basis of a small velocity error.
    if closing < -.5 or (self.ceiling is None and not far and
                         (closing < .5 or distance <= stop + follow*(ego-closing))):
      self.reset()
      return None
    if self.last is None:
      self.since = stamp
    self.last = stamp, slot, distance, closing
    # A far point already passed the preview's 0.5 s quality AND support checks.
    # A newly selected lead must earn its own history unless this is a continuous handoff.
    if not far and self.ceiling is None and stamp-self.since < 500_000_000:
      return None
    seed = max(0., model) if self.ceiling is None else self.ceiling
    value = self.profile(distance, closing, ego, follow, stop, seed, dt)
    if not -.5 <= value <= 2.:
      self.reset()
      return None
    self.from_far = far
    self.ceiling = max(0., value) if closing <= 0. else value
    return self.ceiling

  def publish(self, sm, plan, carrot, far, now):
    cs, md, rs, tracks = (sm[k] for k in ('carState', 'modelV2', 'radarState', 'liveTracks'))
    rt = plan.liveTracksMonoTime
    lead = rs.leadOne
    if (not plan.modelPlusReady or not plan.allowThrottle or not plan.allowBrake
        or plan.shouldStop or plan.fcw or plan.signalAssistAction or md.action.shouldStop
        or not all(sm.valid[k] and sm.alive[k] and 0 < sm.logMonoTime[k] <= now <= sm.logMonoTime[k]+150_000_000
                   for k in ('modelV2', 'liveTracks', 'carState', 'carControl', 'controlsState', 'selfdriveState', 'radarState'))
        or not 0 < md.timestampEof <= sm.logMonoTime['modelV2'] <= now <= md.timestampEof+180_000_000
        or not 0 < rs.mdMonoTime <= sm.logMonoTime['radarState'] <= now <= rs.mdMonoTime+200_000_000
        or rt != sm.logMonoTime['liveTracks'] or _bad(rs.radarErrors) or _bad(tracks.errors) or rs.pv5LeadAmbiguous
        or not (cs.canValid and sm['carControl'].longActive and sm['selfdriveState'].active)
        or cs.gasPressed or cs.brakePressed or cs.canTimeout or cs.stockAeb or cs.stockFcw
        or cs.standstill or cs.cruiseState.standstill or cs.softHoldActive or cs.brakeHoldActive or cs.parkingBrake
        or cs.carrotCruise or cs.gearShifter != 'drive' or cs.leftBlinker or cs.rightBlinker
        or not abs(cs.steeringAngleDeg) <= 5. or sm['selfdriveState'].experimentalMode
        or sm['controlsState'].longControlState != 'pid' or sm['controlsState'].forceDecel
        or md.meta.hardBrakePredicted or md.meta.desire != 'none' or md.meta.laneChangeState != 'off'
        or carrot.prepare_control_active or carrot.atc_active or carrot.lane_change_active or carrot.soft_hold_active
        or (carrot.xState.name not in ('cruise', 'e2eCruise') and not (lead.status and carrot.xState.name == 'lead')) or not 0. < cs.vCruise < 255.
        or not .5 < (cs.vCluRatio or 1.) <= 1.5):
      self.reset()
      return

    cfg = cs.vEgo, plan.tFollow, carrot.stop_distance, md.action.desiredAcceleration
    if not lead.status:
      # Keep the existing raw preview's gates, including conflicts and lane geometry.
      point = far.previous
      if (not rs.leadTwo.status and point is not None and far.ceiling is not None
          and far.brake_supported(md.timestampEof) and cs.vEgo-point.closing > 1.5):
        value = self.step(point.stamp, point.slot, point.d, point.closing, *cfg, far=True)
        if value is not None:
          plan.modelPlusFarLimit = value
      else:
        self.reset()
      return

    # Only a measured, selected and visually supported primary front track can
    # carry the profile inside 80 m. A bare far echo cannot cross this boundary.
    tid = lead.radarTrackId
    if (not plan.hasLead or not lead.radar or not 32 <= tid <= 63 or str(plan.longitudinalPlanSource) not in ('cruise', 'lead0')
        or not .4 <= lead.modelProb <= 1. or lead.cutOutConfidence != 0.
        or (rs.leadTwo.status and not rs.leadTwo.dRel >= lead.dRel)
        or rs.leadCutInRisk.status):
      self.reset()
      return
    if not (plan.fastLeadMask & 1):
      # One model-clock selection may precede the first fast overlay. Preserve
      # only a matching fresh far history, never issue a limit on this tick.
      if not (self.from_far and self.last and self.last[1] == tid and 0 < rt-self.last[0] <= 120_000_000
              and abs(lead.dRel-self.last[2]+self.last[3]*(rt-self.last[0])*1e-9) <= 1.
              and abs(lead.vRel+self.last[3]) <= 1.5):
        self.reset()
      return
    if tid != plan.fastLeadTrackId:
      self.reset()
      return
    point = next((p for p in tracks.points if p.trackId == tid), None)
    if (point is None or point.radarSource != 'frontRadar' or not point.measured or point.trackState != 2
        or point.pv5Substate != 3 or point.pv5MissCount or point.pv5InMyLane not in (1, 2)
        or not 0 < tracks.pv5FrontScanMonoTime <= point.pv5InMyLaneMonoTime <= rt
        or rt-tracks.pv5FrontScanMonoTime >= 50_000_000 or now-tracks.pv5FrontScanMonoTime > 150_000_000
        or not abs(point.dRel-lead.dRel) <= .2+abs(lead.vRel)*.15 or not abs(point.vRel-lead.vRel) <= .01):
      self.reset()
      return
    value = self.step(point.pv5InMyLaneMonoTime, tid, lead.dRel, -lead.vRel, *cfg)
    if value is not None:
      plan.modelPlusGapLimit = value
