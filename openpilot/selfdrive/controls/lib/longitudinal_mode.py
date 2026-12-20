"""Shared longitudinal target selection for openpilot longitudinal control. The original planner stays live for alerts and fallback."""
import math
from typing import NamedTuple


MAX_AGE_NS = 200_000_000
_SOURCES = ('carState', 'selfdriveState', 'modelV2', 'longitudinalPlan', 'radarState', 'driverMonitoringState')


FORWARD_GEARS = ('drive', 'sport', 'eco', 'low', 'brake', 'manumatic')


def read_longitudinal_mode(cp, params):
  """Latch once on process startup. Never grant longitudinal authority."""
  if not cp.openpilotLongitudinalControl or cp.notCar or cp.passive:
    return 1
  mode = params.get("LongitudinalControlMode")
  if type(mode) is not int:
    return 1
  if mode == 5 and getattr(cp, 'brand', '') == 'hyundai' and getattr(cp, 'carFingerprint', '') == 'KIA_PV5':
    return 5
  return mode if mode in (2, 3, 4) else 1


def cruise_ratio(cs):
  # The schema default is zero on platforms without a cluster ratio.
  return 1. if cs.vCluRatio == 0. else cs.vCluRatio


class ModelPlan(NamedTuple):
  aTarget: float
  vTargetNow: float
  jTargetNow: float
  shouldStop: bool
  longitudinalPlanSource: str = 'e2e'
  cruiseCoastingTarget: float = 0.
  cruiseCoastingPercent: int = 0


class ModelLongitudinal:
  def __init__(self, max_kph, fusion=False, *, plus=False, enforcement=False, queue_start=False):
    self.queue = None
    if queue_start:
      if not enforcement:
        raise ValueError("standalone queue start requires mode 5")
      from openpilot.selfdrive.controls.lib.native_plus import QueueDeparture
      self.queue = QueueDeparture(pv5_queue_start=True)
    self.enforcement_limit = None
    self.enforcement_kph = 0
    if enforcement:
      if plus or fusion:
        raise ValueError("enforcement mode requires the native model")
      from openpilot.selfdrive.controls.lib.native_plus_nav import navigation_limit
      self.enforcement_limit = navigation_limit
    self.plus = None
    if plus:
      from openpilot.selfdrive.controls.lib.native_plus import NativePlus
      self.plus = NativePlus()
    self.fusion = fusion
    self.resume_allowed = False
    self.limited = False
    self.max_kph = max_kph
    self.stamp = self.eof = self.frame = 0
    self.accel = self.jerk = 0.
    self.ready = self.primed = False

  @property
  def mode(self):
    if self.enforcement_limit is not None:
      return 5
    return 4 if self.plus is not None else 2 if self.fusion else 3

  def observe(self, sm, now):
    """One sample per camera frame. A repeat from the faster control loop is fine."""
    model = sm['modelV2']
    stamp, eof, frame = sm.logMonoTime['modelV2'], model.timestampEof, model.frameId
    cs, action = sm['carState'], model.action
    departure = self.plus or self.queue
    if not (sm.all_checks(['modelV2', 'carState']) and cs.canValid and not cs.canTimeout and
            str(cs.gearShifter) in FORWARD_GEARS and 0 < eof <= stamp <= now <= eof + MAX_AGE_NS and
            0 < sm.logMonoTime['carState'] <= now <= sm.logMonoTime['carState'] + MAX_AGE_NS and
            model._has('action') and math.isfinite(cs.vEgo) and
            (cs.vEgo >= 0. or (departure is not None and departure.stopped_speed_residual(sm))) and
            math.isfinite(action.desiredAcceleration) and
            math.isfinite(action.desiredVelocity) and action.desiredVelocity >= 0.):
      self.ready = self.primed = False
      return False
    if stamp == self.stamp:
      if eof != self.eof or frame != self.frame:
        self.ready = self.primed = False
      return self.ready
    if stamp < self.stamp or eof <= self.eof or (frame <= self.frame and eof - self.eof <= MAX_AGE_NS):
      self.ready = self.primed = False
      return False
    # Require two successive fresh frames at startup and after a gap. Never
    # differentiate across a reset or a gap in the capture clock.
    dt = eof - self.eof
    contiguous = self.primed and dt <= MAX_AGE_NS and stamp - self.stamp <= MAX_AGE_NS
    self.jerk = max(-5., min(5., (action.desiredAcceleration - self.accel) * 1e9 / dt)) if contiguous else 0.
    self.accel = action.desiredAcceleration
    self.stamp, self.eof, self.frame = stamp, eof, frame
    self.primed = True
    self.ready = contiguous
    return self.ready

  def longitudinal(self, sm, now, force_decel, limits):
    self.limited = self.resume_allowed = False
    self.enforcement_kph = 0
    cs, plan = sm['carState'], sm['longitudinalPlan']
    action = sm['modelV2'].action
    queue = self.queue
    if queue is not None:
      if not cs.standstill or cs.gasPressed or cs.brakePressed or cs.carrotCruise:
        if queue.queue_track is not None:
          queue.reset()
        queue = None
      else:
        queue.begin(cs, sm['radarState'])
        if queue.queue_track is None:
          queue = None
    if self.plus is not None:
      self.plus.begin(cs, sm['radarState'])
      if cs.gasPressed or cs.brakePressed or cs.carrotCruise:
        self.plus.reset()
        return None
      if (plan.longitudinalControlMode != 4 or not self.plus.ready(sm, now, MAX_AGE_NS)
          or cs.brakeHoldActive or cs.parkingBrake or not sm['selfdriveState'].active
          or force_decel or cs.softHoldActive or plan.signalAssistAction == 1):
        return self.plus.fallback(cs, plan, limits, self.accel if self.ready else 0.)
    if queue is not None and (plan.longitudinalControlMode != 5 or not sm['selfdriveState'].active
                              or force_decel or cs.softHoldActive or cs.brakeHoldActive or cs.parkingBrake
                              or plan.signalAssistAction == 1 or plan.shouldStop):
      return queue.fallback(cs, plan, limits, self.accel if self.ready else 0.)
    # Driver, hold, forced deceleration and stock/collision interventions take
    # precedence. A republished radar-only plan cannot refresh a stale camera.
    if (plan.longitudinalControlMode != self.mode or not sm['selfdriveState'].active or force_decel or cs.gasPressed or cs.brakePressed or
        cs.softHoldActive or cs.carrotCruise or plan.signalAssistAction == 1):
      return None
    if (not self.ready or not sm.all_checks(_SOURCES) or
        not all(0 < sm.logMonoTime[k] <= now <= sm.logMonoTime[k] + MAX_AGE_NS for k in _SOURCES) or
        not 0 < plan.modelMonoTime <= self.stamp <= now <= plan.modelMonoTime + MAX_AGE_NS or
        not 0. < cs.vCruise <= self.max_kph or not 0.5 < cruise_ratio(cs) <= 1.5 or
        not plan.allowBrake or not plan.allowThrottle):
      # Fall back to Carrot, but do not let a stale plan command positive
      # acceleration or release an existing stop during requalification.
      if self.plus is not None or queue is not None:
        return (self.plus or queue).fallback(cs, plan, limits, self.accel if self.ready else 0.)
      fallback = ModelPlan(0., cs.vEgo, 0., True) if cs.standstill and math.isfinite(cs.vEgo) else plan
      return fallback, (limits[0], min(0., limits[1])), False

    lead_stop = False
    lead_limit = limits[1]
    if self.fusion:
      if not (0 < plan.fusionLeadSourceTime <= sm.logMonoTime['longitudinalPlan'] <= now <= plan.fusionLeadSourceTime + MAX_AGE_NS and
              -3.5 <= plan.fusionLeadAccel <= 2.):
        return plan, (limits[0], max(limits[0], min(0., limits[1], self.accel))), False
      if plan.fusionLeadPresent:
        lead_limit = plan.fusionLeadAccel
        lead_stop = plan.fusionLeadStop

    if plan.fcw or cs.stockFcw or cs.stockAeb:
      if self.plus is not None or queue is not None:
        return (self.plus or queue).fallback(cs, plan, limits, self.accel)
      # Do not relax a model brake request on the transition to the FCW
      # fallback. Retain the real plan's stop, jerk and PID, cap its output.
      return plan, (limits[0], max(limits[0], min(0., limits[1], self.accel, lead_limit))), False
    # Never authorize departure solely from the model when the planner
    # requires a stop. Preserve the existing stopping controller and soft hold.
    if self.plus is None and plan.shouldStop and not action.shouldStop:
      return None
    # desiredVelocity currently comes from max(plan.v), not v_now. Neutralize
    # the speed PID's P term instead of letting it reverse braking.
    # Limit acceleration to the remaining speed margin over one second.
    ceiling = cs.vCruise * min(1., cruise_ratio(cs)) / 3.6
    speed_limit = min(limits[1], max(limits[0], -0.5, ceiling - cs.vEgo))
    target = max(limits[0], min(speed_limit, self.accel))
    if self.plus is not None:
      chosen, bounds = self.plus.select(sm, now, target, self.jerk, (limits[0], speed_limit), cruise_ratio(cs))
      self.resume_allowed = self.plus.resume_allowed
      return chosen, bounds, True
    # Only a confirmed PV5 queue departure can override a short native stop.
    # Use the dedicated enforcement profile, never the generic navigation winner.
    jerk = self.jerk
    if self.enforcement_limit is not None:
      self.enforcement_kph, cap = self.enforcement_limit(sm, now, cruise_ratio(cs), enforcement_only=True,
                                                         stopped_residual=queue is not None and cs.vEgo < 0.)
      if cap < speed_limit:
        speed_limit = max(limits[0], cap)
        if target > speed_limit:
          target = speed_limit
          jerk = min(jerk, 0.)
      # Keep the ordinary native path outside a stopped queue. A zero request
      # must keep StopReq asserted while the stopping filter confirms motion.
      if queue is not None and (action.shouldStop or target == 0. or cs.vEgo < 0. or queue.launch_sample is not None):
        if not queue.ready(sm, now, MAX_AGE_NS):
          return queue.fallback(cs, plan, limits, self.accel)
        radar_time = sm['radarState'].mdMonoTime
        current = 0 < radar_time <= sm.logMonoTime['radarState'] <= now <= radar_time + MAX_AGE_NS
        chosen, bounds = queue.finish(sm, now, target, jerk, limits[0], speed_limit, cs.vEgo, action.shouldStop, current)
        self.resume_allowed = queue.resume_allowed
        return chosen, bounds, True
    if self.fusion and (lead_limit < target or (lead_stop and not action.shouldStop)):
      self.limited = True
      speed_limit = max(limits[0], min(speed_limit, lead_limit))
      target = min(target, speed_limit)
    if action.shouldStop or lead_stop:
      speed_limit = min(0., speed_limit)
      target = min(0., target)
    # A retained PID integral may not turn a brake request into acceleration.
    if target <= 0.:
      speed_limit = min(0., speed_limit)
    self.resume_allowed = target > 0. and not (action.shouldStop or lead_stop)
    if self.limited:
      jerk = min(jerk, 0.)
    return ModelPlan(target, cs.vEgo, jerk, action.shouldStop or lead_stop), (limits[0], speed_limit), True
