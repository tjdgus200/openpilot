"""Optional model curvature source. No controller, actuator or engagement policy here."""
import math

from openpilot.selfdrive.controls.lib.drive_helpers import MAX_CURVATURE

MAX_SAMPLE_AGE_NS = 200_000_000


def read_lateral_mode(cp, params):
  """Read once at startup, independent of stock ACC and longitudinal mode."""
  if cp.notCar or cp.passive:
    return 1
  mode = params.get("LateralControlMode")
  return 2 if type(mode) is int and mode == 2 else 1


class ModelLateral:
  def __init__(self):
    self.stamp = self.eof = self.frame = 0
    self.target = None
    self.ready = False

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
