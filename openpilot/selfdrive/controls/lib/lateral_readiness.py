import math
from dataclasses import dataclass

from openpilot.common.pv5_parked_dashcam import FRESH_NS, fresh


LATERAL_SERVICES = ('modelV2', 'liveParameters', 'livePose', 'selfdriveState', 'onroadEvents')


@dataclass
class LateralStartupGate:
  # One-way, process-lifetime latch. Engagement changes and later input failures
  # do not rearm this startup check; existing runtime safety policy owns those.
  ready: bool = False

  def update(self, sm, CS, boundary_service):
    if not self.ready:
      self.ready = service_ready(sm, boundary_service) and lateral_inputs_ready(sm, CS)
    return self.ready


class Pv5SteeringResumeGate:
  """Require a continuous 250 ms of new, valid estimates before a new lateral activation."""
  def __init__(self):
    self.epoch = 0
    self.valid_since = 0
    self.last_stamp = 0
    self.active = False
    self.waiting = False

  def allow(self, sm, requested, driving_gear, now):
    state = sm['selfdriveState']
    epoch = state.pv5ParkedResumeMonoTime
    qualified = True
    if epoch or self.epoch:
      state_stamp = sm.logMonoTime['selfdriveState']
      state_ok = epoch <= state_stamp and fresh(sm.valid['selfdriveState'], state_stamp, now)
      if state_ok and epoch > self.epoch:
        self.epoch = epoch
        self.valid_since = self.last_stamp = 0
      stamp = sm.logMonoTime['liveParameters']
      lp = sm['liveParameters']
      if (not state_ok or state.parkedDashcamRequested or stamp <= self.epoch or
          not fresh(sm.valid['liveParameters'], stamp, now) or not live_parameters_ready(sm) or
          not (lp.angleOffsetValid and lp.angleOffsetAverageValid and lp.steerRatioValid and
               lp.stiffnessFactorValid and math.isfinite(lp.angleOffsetAverageDeg))):
        self.valid_since = 0
      elif not self.valid_since or not 0 <= stamp - self.last_stamp < FRESH_NS:
        self.valid_since = stamp
      self.last_stamp = stamp
      qualified = self.valid_since > 0 and stamp - self.valid_since >= FRESH_NS
    # Existing fault/takeover policy owns a maneuver already in progress. An
    # interruption drops active immediately and requires qualification on re-entry.
    self.active = requested and (self.active or qualified)
    self.waiting = driving_gear and not state.parkedDashcamRequested and not self.active and not qualified
    return self.active


def service_ready(sm, service):
  # A default SubMaster message is not an input, even during startup grace.
  if service == 'onroadEvents':
    # selfdrived publishes a 1 Hz heartbeat AND every event change. Pedal or
    # steering-override transitions legitimately exceed the fixed rate's upper
    # bound. Keep receipt, validity and liveness checks without rejecting bursts.
    return sm.seen[service] and sm.valid[service] and sm.alive[service]
  return sm.seen[service] and sm.all_checks([service])


def live_parameters_ready(sm):
  lp = sm['liveParameters']
  return (service_ready(sm, 'liveParameters') and lp.valid and lp.sensorValid and lp.posenetValid and
          all(math.isfinite(x) for x in (lp.steerRatio, lp.stiffnessFactor, lp.angleOffsetDeg, lp.roll)) and
          lp.steerRatio > 1.0 and lp.stiffnessFactor > 0.0)


@dataclass(frozen=True)
class NominalLateralParameters:
  steerRatio: float
  stiffnessFactor: float = 1.0
  angleOffsetDeg: float = 0.0
  roll: float = 0.0


def lateral_vehicle_parameters(sm, CP):
  # Keep nominal geometry while live inputs are absent/invalid. This fallback
  # is for inactive calculations; it does not grant permission to steer.
  return sm['liveParameters'] if live_parameters_ready(sm) else NominalLateralParameters(CP.steerRatio)


def lateral_inputs_ready(sm, CS):
  if not all(service_ready(sm, s) for s in LATERAL_SERVICES) or not live_parameters_ready(sm):
    return False
  if not CS.canValid or CS.steerFaultTemporary or CS.steerFaultPermanent:
    return False
  if not all(math.isfinite(x) for x in (CS.vEgo, CS.steeringAngleDeg, CS.steeringRateDeg, CS.steeringTorque)):
    return False
  if any(e.name == 'selfdriveInitializing' for e in sm['onroadEvents']):
    return False
  pose = sm['livePose']
  if not (pose.inputsOK and pose.posenetOK and pose.sensorsOK):
    return False
  if not math.isfinite(sm['modelV2'].action.desiredCurvature):
    return False
  # The lane planner is an additional input when it requests lane-line use.
  # A missing planner cannot supply this flag; model-only control still needs
  # all of the common lateral inputs above.
  if sm['lateralPlan'].useLaneLines:
    plan = sm['lateralPlan']
    if not service_ready(sm, 'lateralPlan') or not plan.mpcSolutionValid:
      return False
    if not (len(plan.psis) == len(plan.curvatures) == len(plan.distances) == 17):
      return False
    if not all(math.isfinite(x) for values in (plan.psis, plan.curvatures, plan.distances) for x in values):
      return False
  return True
