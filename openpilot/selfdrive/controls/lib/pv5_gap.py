"""Mode 4 only. Restrict acceleration for a verified PV5 front radar lead."""
import ctypes
import hashlib
import math
import os
from pathlib import Path
import sys
from typing import NamedTuple

from openpilot.selfdrive.controls.lib.pv5_far_radar import _bad, _can_acquire, _continuous, _echo, _Echo, moving_vision_min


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


class _Approach(NamedTuple):
  echo: _Echo
  mt: int
  frame: int
  scan: int
  first_mt: int
  first_stamp: int
  last_far_stamp: int

  @property
  def selected(self):
    return self.echo.stamp > self.last_far_stamp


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
    self.approach = None

  def _observe(self, sm, far, rt, now, lead, *, first_overlay=False, weak=False):
    """Only transfer consecutive, independently matched moving observations."""
    md, tracks, rs = sm['modelV2'], sm['liveTracks'], sm['radarState']
    mt, scan = md.timestampEof, tracks.pv5FrontScanMonoTime
    old = self.approach
    if (not far.plus or rs.leadTwo.status or rs.leadCutInRisk.status or not math.isfinite(md.action.desiredAcceleration)
        or not 0 < scan <= now <= scan+150_000_000
        or not math.isfinite(sm['carState'].vEgo) or sm['carState'].vEgo < 10.
        or not scan <= rt < scan+50_000_000 or abs(mt-rt) > 100_000_000):
      return None

    # The far stage has already dropped its target at 40% or lead selection.
    # Recheck that same physical return, including lane geometry and conflicts.
    if lead.status or far.vision_handoff == mt:
      if len(md.leadsV3) < 3 or not all(0 <= a.prob <= 1 for a in md.leadsV3):
        return None
      if weak:
        # Radar-only selections can carry zero modelProb. Only a fresh,
        # aligned primary image can provide the missing evidence. Keep the
        # existing strong-vision transition separate, including forecast vetoes.
        if any(a.prob >= .40 for a in md.leadsV3):
          return None
      elif old is None or md.leadsV3[0].prob < .40:
        return None
      echo = _echo(md, tracks, rt, sm['carState'].vEgo, far.delay, True)
    else:
      echo = far.previous
      if echo is None or far.mt != mt or far.scan != scan:
        return None
    if (echo is None or not echo.matched or not echo.confirmed_state or sm['carState'].vEgo-echo.closing <= 1.5
        or sum(p.trackId == echo.slot for p in tracks.points) != 1
        or (lead.status and (echo.slot != lead.radarTrackId or not abs(lead.dRel-echo.d) <= 1.+.1*echo.closing
                             or not abs(lead.vRel+echo.closing) <= 1.5))):
      return None
    if weak and lead.modelProb != 0. and lead.modelProb < moving_vision_min(echo.d):
      return None
    if old and _continuous(old.echo, echo, md, scan, old.mt, old.frame, old.scan, first_overlay=first_overlay):
      if (old.selected and not lead.status) or (first_overlay and echo.stamp-old.last_far_stamp > 120_000_000):
        return None
      last_far_stamp = old.last_far_stamp if lead.status else echo.stamp
      return _Approach(echo, mt, md.frameId, scan, old.first_mt, old.first_stamp, last_far_stamp)
    if weak:
      # An already selected radar-only track can enter within 100 m. Start
      # both clocks from scratch. A discontinuity never inherits a timer.
      if old is not None:
        return None
      return _Approach(echo, mt, md.frameId, scan, mt, echo.stamp, 0)
    if lead.status or far.vision_handoff == mt or not _can_acquire(echo, sm['carState'].vEgo, far.plus):
      return None
    return _Approach(echo, mt, md.frameId, scan, mt, echo.stamp, echo.stamp)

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
      # The ordinary selected timer runs independently. Never backdate it:
      # partial evidence must keep passing the stricter checks until both
      # camera and front scan clocks have covered a full half second.
      a = self.approach
      if not (a and a.selected and a.echo.slot == slot and a.echo.stamp == stamp
              and a.mt-a.first_mt >= 500_000_000 and stamp-a.first_stamp >= 500_000_000):
        return None
    self.approach = None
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
      evidence = None
      if not plan.hasLead and not plan.fastLeadMask and (far.previous is not None or self.approach is not None):
        evidence = self._observe(sm, far, rt, now, lead)
      # Keep the existing raw preview's gates, including conflicts and lane geometry.
      point = far.previous
      if (not rs.leadTwo.status and point is not None and far.ceiling is not None
          and far.brake_supported(md.timestampEof) and cs.vEgo-point.closing > 1.5):
        value = self.step(point.stamp, point.slot, point.d, point.closing, *cfg, far=True)
        if value is not None:
          plan.modelPlusFarLimit = value
          self.approach = evidence
      else:
        self.reset()
        self.approach = evidence
      return

    # Only a measured, selected and visually supported primary front track can
    # carry the profile inside 80 m. A bare far echo cannot cross this boundary.
    tid = lead.radarTrackId
    if (not plan.hasLead or not lead.radar or not 32 <= tid <= 63 or str(plan.longitudinalPlanSource) not in ('cruise', 'lead0')
        or not 0. <= lead.modelProb <= 1. or lead.cutOutConfidence != 0.
        or (rs.leadTwo.status and not rs.leadTwo.dRel >= lead.dRel)
        or rs.leadCutInRisk.status):
      self.reset()
      return
    point = next((p for p in tracks.points if p.trackId == tid), None)
    if (point is None or point.radarSource != 'frontRadar' or not point.measured or point.trackState != 2
        or point.pv5Substate != 3 or point.pv5MissCount or point.pv5InMyLane not in (1, 2)
        or not 0 < tracks.pv5FrontScanMonoTime <= point.pv5InMyLaneMonoTime <= rt
        or rt-tracks.pv5FrontScanMonoTime >= 50_000_000 or now-tracks.pv5FrontScanMonoTime > 150_000_000
        or not math.isfinite(point.dRel) or not math.isfinite(point.vRel)):
      self.reset()
      return
    overlay = bool(plan.fastLeadMask & 1)
    if overlay and (tid != plan.fastLeadTrackId or not abs(point.dRel-lead.dRel) <= .2+abs(lead.vRel)*.15
                    or not abs(point.vRel-lead.vRel) <= .01):
      self.reset()
      return

    # The already active far profile has its own continuous handoff below.
    # An unfinished approach carries elapsed evidence only, never an old limit.
    weak = lead.modelProb < .40
    if weak:
      previous = self.approach
      if not overlay and (not previous or previous.selected or plan.fastLeadMask):
        self.reset()
        return
      first = bool(overlay and previous and previous.selected and previous.last_far_stamp)
      current = self._observe(sm, far, rt, now, lead, first_overlay=first, weak=True)
      if current is None:
        self.reset()
        return
      # last_far_stamp is only needed until the first selected overlay.
      if overlay and current.last_far_stamp:
        current = current._replace(last_far_stamp=0)
      if (not overlay or current.mt-current.first_mt < 500_000_000
          or current.echo.stamp-current.first_stamp < 500_000_000):
        self.reset()
        self.approach = current
        return
      self.approach = current
    elif self.from_far:
      self.approach = None
    elif self.approach is not None:
      previous = self.approach
      first_overlay = bool(previous.selected and previous.last_far_stamp and self.last is None and overlay)
      current = self._observe(sm, far, rt, now, lead, first_overlay=first_overlay)
      if not overlay:
        self.reset()
        if not previous.selected and not plan.fastLeadMask:
          self.approach = current
        return
      self.approach = current
    if not overlay and not self.from_far:
      self.reset()
      return
    if not overlay:
      # An already active profile also loses its history on a missing or
      # invalid direct measurement during the wait for the first overlay.
      if not (self.last and self.last[1] == tid and 0 < rt-self.last[0] <= 120_000_000
              and sum(p.trackId == tid for p in tracks.points) == 1
              and self.last[0] < point.pv5InMyLaneMonoTime
              and abs(point.dRel-self.last[2]+self.last[3]*(point.pv5InMyLaneMonoTime-self.last[0])*1e-9) <= 1.
              and abs(point.vRel+self.last[3]) <= 1.5
              and abs(lead.dRel-self.last[2]+self.last[3]*(rt-self.last[0])*1e-9) <= 1.
              and abs(lead.vRel+self.last[3]) <= 1.5):
        self.reset()
      return
    value = self.step(point.pv5InMyLaneMonoTime, tid, lead.dRel, -lead.vRel, *cfg)
    if value is not None:
      plan.modelPlusGapLimit = value
      if weak:
        # The consumer sees full radard, not this projected fast measurement.
        plan.modelPlusGapVisionDistance = current.echo.d
        self.approach = current
