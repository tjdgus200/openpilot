"""Optional model curvature source. No controller, actuator or engagement policy here."""
import math

from openpilot.cereal import car
from openpilot.common.realtime import DT_CTRL
from openpilot.selfdrive.controls.lib.drive_helpers import MAX_CURVATURE

MAX_SAMPLE_AGE_NS = 200_000_000


def supports_pv5_smoothing(cp):
  return (not cp.notCar and not cp.passive and cp.brand == "hyundai" and getattr(cp, "carFingerprint", None) == "KIA_PV5"
          and cp.steerControlType == car.CarParams.SteerControlType.angle)


def pv5_filter_delay(sm, now_ns):
  """Additional seconds for this inference only, from the active filter, never a second Params poll."""
  cc = sm['carControl']
  stamp = sm.logMonoTime['carControl']
  if not (sm.valid['carControl'] and sm.alive['carControl'] and cc.latActive
          and 0 < stamp <= now_ns <= stamp + MAX_SAMPLE_AGE_NS):
    return 0.
  ticks = cc.pv5LateralFilterCs  # UInt8, zero on older senders and all other modes
  return ticks * .01 if 1 <= ticks <= 30 else 0.


def read_lateral_mode(cp, params):
  """Read once at startup, independent of stock ACC and longitudinal mode."""
  if cp.notCar or cp.passive:
    return 1
  mode = params.get("LateralControlMode")
  if type(mode) is not int:
    return 1
  if mode == 3 and supports_pv5_smoothing(cp):
    return 3
  return 2 if mode == 2 else 1


class ModelLateral:
  def __init__(self, mode=2):
    self.mode = mode
    self.filter_cs = 0
    self._next_read = 0
    self._alpha = 1.
    self.stamp = self.eof = self.frame = 0
    self.target = None
    self.ready = False

  def control_target(self, target, previous, params, frame):
    """One optional filter on the published action, before the common limits."""
    if self.mode != 3:
      return target
    if frame >= self._next_read:
      # Same hundredths of a second as the web control. No settings I/O per tick.
      value = params.get("LatSmoothSec")
      self.filter_cs = value if type(value) is int and 1 <= value <= 30 else 13
      self._alpha = -math.expm1(-DT_CTRL / (self.filter_cs * 0.01))
      self._next_read = frame + 25
    # Use the last limited command. No independent filter state survives a dropout.
    return previous + self._alpha * (target - previous)

  def observe(self, sm, now, boot):
    """Accept controller repeats, never a re-stamped old camera frame.

    Return None until two consecutive fresh frames after startup or an input
    fault. A new result may only narrow the existing lateral admission.
    """
    md, cs = sm['modelV2'], sm['carState']
    stamp, eof, frame = sm.logMonoTime['modelV2'], md.timestampEof, md.frameId
    car_stamp = sm.logMonoTime['carState']
    if not (sm.all_checks(['modelV2', 'carState']) and cs.canValid and not cs.canTimeout and
            # AGNOS camera EOF includes suspend time. Compare ages, not absolute timestamps.
            stamp > 0 and eof > 0 and 0 <= now - stamp <= boot - eof <= MAX_SAMPLE_AGE_NS and
            0 < car_stamp <= now <= car_stamp + MAX_SAMPLE_AGE_NS and md._has('action') and
            math.isfinite(cs.vEgo) and cs.vEgo >= 0. and math.isfinite(cs.steeringAngleDeg) and
            abs(md.action.desiredCurvature) <= MAX_CURVATURE):
      self.target = None
      self.ready = False
      return None

    target = md.action.desiredCurvature
    if stamp == self.stamp and eof == self.eof and frame == self.frame and target == self.target:
      return self.target if self.ready else None

    dt = eof - self.eof
    if stamp <= self.stamp or dt <= 0 or (frame <= self.frame and dt <= MAX_SAMPLE_AGE_NS):
      self.target = None
      self.ready = False
      return None

    self.ready = self.target is not None and dt <= MAX_SAMPLE_AGE_NS and stamp - self.stamp <= MAX_SAMPLE_AGE_NS
    self.stamp, self.eof, self.frame, self.target = stamp, eof, frame, target
    return target if self.ready else None
