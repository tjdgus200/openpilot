"""Mode 4. Apply only navigation, queue and corroborated range constraints to the native request."""
import math

from openpilot.selfdrive.controls.lib.longitudinal_mode import ModelPlan
from openpilot.selfdrive.controls.lib.native_plus_nav import navigation_limit
from openpilot.selfdrive.controls.lib.pv5_stationary import stationary_request


def _stationary(cs):
  return cs.standstill or cs.vEgo <= .1 or cs.cruiseState.standstill


def _radar_ok(radar):
  err = radar.radarErrors
  return not (radar.pv5LeadAmbiguous or err.canError or err.radarFault or
              getattr(err, 'wrongConfig', False) or getattr(err, 'radarUnavailableTemporary', False))


class NativePlus:
  def __init__(self):
    self.pv5_stationary = False
    self.reset()

  def reset(self):
    self.queue_track = None
    self.released_track = -1
    self.release_until = 0
    self.resume_allowed = False
    self.nav_kph = 0

  def begin(self, cs, radar):
    self.resume_allowed = False
    self.nav_kph = 0
    if not _stationary(cs):
      self.reset()
    elif self.queue_track is None and radar.leadOne.status:
      # Losing the original target must not turn a queue into an empty-road start.
      lead = radar.leadOne
      self.queue_track = lead.radarTrackId if lead.radar else -1

  @staticmethod
  def ready(sm, now, age):
    plan = sm['longitudinalPlan']
    stamp = sm.logMonoTime['longitudinalPlan']
    radar = plan.deprecated.radarStateMonoTime
    fast = plan.liveTracksMonoTime
    return (plan.modelPlusReady and all(map(math.isfinite, (plan.aTarget, plan.vTargetNow, plan.jTargetNow)))
            and 0 < radar <= stamp <= now <= radar + age
            and (not plan.fastLeadMask or 0 < fast <= stamp <= now <= fast + age))

  def fallback(self, cs, plan, limits, model):
    self.released_track = -1
    lower, upper = limits
    upper = max(lower, min(0., upper, model))
    if _stationary(cs) or not all(map(math.isfinite, (plan.aTarget, plan.vTargetNow, plan.jTargetNow))):
      accel = max(lower, min(upper, plan.aTarget)) if math.isfinite(plan.aTarget) else upper
      plan = ModelPlan(accel, 0. if _stationary(cs) else cs.vEgo, 0., _stationary(cs) or plan.shouldStop)
    return plan, (lower, upper), False

  def _depart(self, cs, radar, plan, now):
    if not _radar_ok(radar) or not (plan.aTarget > 0. or plan.vTargetNow > cs.vEgo):
      return False
    lead = radar.leadOne
    if self.queue_track is None:
      return not (plan.hasLead or lead.status or radar.leadTwo.status)
    # The stopping filter is cleared when LongControl transitions to PID.
    # Bridge that transition only while the same measured lead keeps opening.
    return (plan.hasLead and lead.status and lead.radar and self.queue_track >= 0
            and lead.radarTrackId == self.queue_track
            and (self.queue_track == plan.modelPlusGoTrack or (now <= self.release_until and self.queue_track == self.released_track))
            and all(map(math.isfinite, (lead.dRel, lead.vRel, lead.vLead)))
            and lead.dRel > .2 and lead.vRel > 0. and lead.vLead > 0.)

  def select(self, sm, now, target, jerk, limits, ratio):
    cs, plan, radar = sm['carState'], sm['longitudinalPlan'], sm['radarState']
    lead = radar.leadOne
    lower, upper = limits
    self.nav_kph, nav = navigation_limit(sm, now, ratio)
    upper = min(upper, nav)
    tracks = plan.liveTracksMonoTime
    radar_time = radar.mdMonoTime
    current = 0 < radar_time <= sm.logMonoTime['radarState'] <= now <= radar_time + 200_000_000
    if (current and cs.vEgo >= 10. and not (plan.hasLead or lead.status or radar.leadTwo.status or cs.leftBlinker or cs.rightBlinker)
        and _radar_ok(radar) and not sm['selfdriveState'].experimentalMode
        and 0 < tracks <= sm.logMonoTime['longitudinalPlan'] <= now <= tracks + 150_000_000
        and -.5 <= plan.modelPlusFarLimit <= 2.):
      upper = min(upper, plan.modelPlusFarLimit)

    # The far limit never follows a selected lead. Check the new plan's
    # *separate* limit against the current primary identity before each use.
    gap_limit = getattr(plan, 'modelPlusGapLimit', -1.)
    if (-.5 <= gap_limit <= 2. and current and cs.vEgo >= 10. and _radar_ok(radar)
        and plan.hasLead and (plan.fastLeadMask & 1) and lead.status and lead.radar
        and 32 <= plan.fastLeadTrackId == lead.radarTrackId <= 63
        and 0 < tracks <= sm.logMonoTime['longitudinalPlan'] <= now <= tracks + 150_000_000
        and 0 < plan.deprecated.radarStateMonoTime <= sm.logMonoTime['radarState']
        and .4 <= lead.modelProb <= 1. and lead.cutOutConfidence == 0. and not radar.leadCutInRisk.status
        and (not radar.leadTwo.status or radar.leadTwo.dRel >= lead.dRel)
        and cs.vEgo + lead.vRel > 1.5 and .2 < lead.dRel <= 409.55
        and lead.vRel <= .5 and (lead.vRel < 0. or gap_limit >= 0.)
        and abs(cs.steeringAngleDeg) <= 5. and not (cs.leftBlinker or cs.rightBlinker or cs.standstill)
        and not (sm['selfdriveState'].experimentalMode or plan.shouldStop or sm['modelV2'].action.shouldStop)):
      upper = min(upper, gap_limit)

    # Keep the native stop/start decision. Bound both the target and PID
    # headroom with this plan's existing ACC request, never a held command.
    if self.pv5_stationary and current and stationary_request(sm, plan, now):
      upper = min(upper, plan.aTarget)

    stop = plan.shouldStop or sm['modelV2'].action.shouldStop
    speed = cs.vEgo
    queue = (cs.vEgo <= 5. and plan.hasLead and lead.status and 0. < lead.dRel <= 12.
             and abs(lead.vLead) <= .3 and str(plan.longitudinalPlanSource) == 'lead0')
    if queue or plan.shouldStop:
      upper = min(upper, plan.aTarget)
      speed = min(speed, max(0., plan.vTargetNow))

    if _stationary(cs):
      stale_lead = not current and (self.queue_track is not None or plan.hasLead)
      if stop or min(target, upper) <= 0. or stale_lead or not self._depart(cs, radar, plan, now):
        stop = True
        self.released_track = -1
      elif self.queue_track is not None and self.released_track != self.queue_track:
        self.release_until = now + 1_000_000_000
        self.released_track = self.queue_track
    if stop:
      upper = min(0., upper)
    upper = max(lower, upper)
    if upper < target:
      target = upper
      if not sm['modelV2'].action.shouldStop:
        jerk = min(0., jerk)
    if target <= 0.:
      upper = max(lower, min(0., upper))
    self.resume_allowed = target > 0. and not stop
    return ModelPlan(target, speed, jerk, stop), (lower, upper)
