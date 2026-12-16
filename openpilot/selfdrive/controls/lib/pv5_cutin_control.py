"""PV5 positive acceleration cap. No planner, lead selection or CAN writes."""
import math

from openpilot.selfdrive.controls.lib.pv5_cutin_accel_hold import Pv5CutInAccelHold

_INPUTS = ("carState", "radarState", "longitudinalPlan", "modelV2", "selfdriveState")


class Pv5AccelerationGuard:
  def __init__(self):
    self.hold = Pv5CutInAccelHold()

  def apply(self, accel, sm, now_ns, active_pid):
    cs, radar, plan = sm["carState"], sm["radarState"], sm["longitudinalPlan"]
    errors = radar.radarErrors
    active = (active_pid and math.isfinite(accel) and math.isfinite(cs.vEgo) and cs.vEgo > 0.3
              and cs.canValid and not cs.canTimeout and str(cs.gearShifter) == "drive"
              and not (cs.standstill or cs.cruiseState.standstill or cs.softHoldActive or cs.brakePressed or cs.gasPressed)
              and not sm["selfdriveState"].experimentalMode
              and not (plan.shouldStop or plan.fcw or errors.canError or errors.radarFault
                       or errors.wrongConfig or errors.radarUnavailableTemporary)
              and sm.all_checks(_INPUTS)
              and all(0 < sm.logMonoTime[k] <= now_ns <= sm.logMonoTime[k] + 160_000_000 for k in _INPUTS)
              and 0 < radar.mdMonoTime <= now_ns <= radar.mdMonoTime + 200_000_000
              and 0 < radar.carStateMonoTime <= now_ns <= radar.carStateMonoTime + 200_000_000)
    # Signalling cancels qualification, but must not produce a step up in acceleration.
    allow_entry = (not cs.leftBlinker and not cs.rightBlinker
                   and str(sm["modelV2"].meta.laneChangeState) == "off" and plan.aTarget > 0.0)
    return self.hold.update(accel, cs.vEgo, radar, sm.logMonoTime["radarState"], now_ns,
                            active and math.isfinite(plan.aTarget), allow_entry=allow_entry)
