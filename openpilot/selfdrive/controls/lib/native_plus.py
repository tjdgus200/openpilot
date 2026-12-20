"""Shared stopped-lead departure checks and mode 4 navigation and range constraints."""
import math

from openpilot.selfdrive.controls.lib.longitudinal_mode import ModelPlan
from openpilot.selfdrive.controls.lib.longitudinal_stopping_lead import DEPARTURE_DISTANCE, DEPARTURE_TIME
from openpilot.selfdrive.controls.lib.native_plus_nav import navigation_limit
from openpilot.selfdrive.controls.lib.pv5_far_radar import moving_vision_min
from openpilot.selfdrive.controls.lib.pv5_stationary import stationary_request


# One least-significant step in the four-wheel mean (Hyundai CAN FD).
PV5_ZERO_RESIDUAL = .03125 / 3.6 / 4.


def _stationary(cs):
  return cs.standstill or cs.vEgo <= .1 or cs.cruiseState.standstill


def _radar_ok(radar):
  err = radar.radarErrors
  return not (radar.pv5LeadAmbiguous or err.canError or err.radarFault or
              getattr(err, 'wrongConfig', False) or getattr(err, 'radarUnavailableTemporary', False))


def _gap_vision(sm, plan, lead, now):
  distance = getattr(plan, 'modelPlusGapVisionDistance', 0.)
  if distance == 0.:
    return .40 <= lead.modelProb <= 1.
  # Only accept the exact radar and model samples checked by the planner.
  # Neither an old strong plan nor a newer, unrelated image can fill a gap.
  md = sm['modelV2']
  if (not 0. <= lead.modelProb < .40 or not 80. <= distance <= 409.55 or not lead.vRel < 0.
      or not abs(lead.dRel-distance) <= 1. + .20*abs(lead.vRel)
      or sm['radarState'].leadTwo.status or plan.fcw or plan.signalAssistAction
      or not plan.modelPlusReady or not plan.allowBrake or not plan.allowThrottle
      or not 0 < md.timestampEof <= plan.modelMonoTime == sm.logMonoTime['modelV2'] <= now <= md.timestampEof+180_000_000
      or plan.deprecated.radarStateMonoTime != sm.logMonoTime['radarState']
      or len(md.leadsV3) < 3 or not all(0. <= a.prob < .40 for a in md.leadsV3)):
    return False
  a = md.leadsV3[0]
  minimum = moving_vision_min(distance)
  return (a.prob >= minimum and (lead.modelProb == 0. or lead.modelProb >= minimum)
          and len(a.x) > 0 and len(a.y) > 0 and len(a.v) > 0
          and abs(a.x[0]-1.52-distance) <= min(.10*distance, 10.)
          and abs(a.y[0]+lead.yRel) <= 1.25 and a.v[0] > 1.5 and abs(a.v[0]-lead.vLead) <= 4.)


class QueueDeparture:
  """Remember the original stopped track. Never cache a launch acceleration."""
  def __init__(self, *, pv5_queue_start=False):
    self.pv5_queue_start = pv5_queue_start
    self.reset()

  def reset(self):
    self.queue_track = None
    self.released_track = -1
    self.release_until = 0
    self.carrot_launch = False
    self.launch_sample = None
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
    self.carrot_launch = False
    self.launch_sample = None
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

  def stopped_speed_residual(self, sm):
    # The speed filter can decay through zero at rest. This exception
    # requires four zero readings and a previously selected front track.
    cs = sm['carState']
    if not (self.pv5_queue_start and self.queue_track is not None and 32 <= self.queue_track <= 63
            and cs.standstill and cs.gearShifter == 'drive' and -PV5_ZERO_RESIDUAL <= cs.vEgo < 0. and cs.vEgoRaw == 0.):
      return False
    wheels, lead = cs.wheelSpeeds, sm['radarState'].leadOne
    return (wheels.fl == wheels.fr == wheels.rl == wheels.rr == 0.
            and lead.status and lead.radar and lead.radarTrackId == self.queue_track)

  def _carrot_queue_start(self, sm, now, needs_acc):
    """Only after _depart confirms the original measured lead, never on an empty road."""
    cs, plan, radar = sm['carState'], sm['longitudinalPlan'], sm['radarState']
    lead, other = radar.leadOne, radar.leadTwo
    action = sm['modelV2'].action
    if self.released_track >= 0 and now > self.release_until:
      return False
    # Carrot can report cruise as the limiting obstacle while following a
    # departing lead. Require XState.lead and the actual measured identity.
    # Raw wheel speed can cross the launch threshold before standstill
    # clears. Do not reapply a stop once the native model is driving.
    at_rest = cs.standstill and cs.vEgo <= .1 and cs.vEgoRaw <= .1
    return ((at_rest or not needs_acc) and math.isfinite(cs.vEgoRaw) and cs.vEgoRaw >= 0. and cs.gearShifter == 'drive'
            and not cs.cruiseState.standstill and not sm['selfdriveState'].experimentalMode
            and plan.xState == 0 and plan.longitudinalPlanSource in ('lead0', 'cruise')
            and plan.signalAssistAction in (0, 3) and plan.trafficState in (0, 2) and plan.signalObservationColor in (0, 2)
            and not plan.shouldStop and 0. < plan.aTarget <= 2.5 and plan.vTargetNow >= 0.
            and len(plan.speeds) > 0 and math.isfinite(plan.speeds[-1]) and plan.speeds[-1] > .1
            and action.desiredAcceleration >= 0. and action.desiredVelocity > .1
            and 32 <= lead.radarTrackId <= 63 and lead.dRel <= 12. and lead.vLead > .3
            and .7 <= lead.modelProb <= 1. and lead.cutOutConfidence == 0. and not radar.leadCutInRisk.status
            and (not other.status or (math.isfinite(other.dRel) and other.dRel > lead.dRel))
            and (not (plan.fastLeadMask & 1) or plan.fastLeadTrackId == lead.radarTrackId)
            and plan.deprecated.radarStateMonoTime <= sm.logMonoTime['radarState'])

  def finish(self, sm, now, target, jerk, lower, upper, speed, stop, current):
    cs, plan, radar = sm['carState'], sm['longitudinalPlan'], sm['radarState']
    lead, radar_time = radar.leadOne, radar.mdMonoTime
    if _stationary(cs):
      stale_lead = not current and (self.queue_track is not None or plan.hasLead)
      departing = not stale_lead and self._depart(cs, radar, plan, now)
      # A short-horizon model stop can lag a confirmed queue departure.
      # Borrow only this cycle's Carrot ACC request, including its PID speed
      # reference. Never synthesize a launch pulse or relax a brake request.
      if self.pv5_queue_start and self.queue_track is not None and departing and upper > 0.:
        needs_acc = stop or target == 0.
        if self.launch_sample is not None or needs_acc or cs.vEgo < 0.:
          if not self._carrot_queue_start(sm, now, needs_acc):
            departing = False
          elif needs_acc and (self.released_track < 0 or self.carrot_launch):
            if self.launch_sample is None:
              self.launch_sample = radar_time, lead.dRel
            self.carrot_launch = True
            upper = min(upper, plan.aTarget)
            target, speed, jerk, stop = upper, plan.vTargetNow, plan.jTargetNow, False
          elif self.carrot_launch:
            # Native has caught up. Permit its normal one-second handoff
            # once, only with new same-track motion since the ACC release.
            stamp, distance = self.launch_sample
            if radar_time - stamp >= DEPARTURE_TIME * 1e9 and lead.dRel - distance >= DEPARTURE_DISTANCE:
              self.release_until = now + 1_000_000_000
            self.carrot_launch = False
      if stop or min(target, upper) <= 0. or not departing:
        stop = True
        self.released_track = -1
        self.carrot_launch = False
        self.launch_sample = None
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


class NativePlus(QueueDeparture):
  def __init__(self):
    super().__init__()
    self.pv5_stationary = False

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
        and lead.cutOutConfidence == 0. and not radar.leadCutInRisk.status
        and _gap_vision(sm, plan, lead, now)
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

    return self.finish(sm, now, target, jerk, lower, upper, speed, stop, current)
