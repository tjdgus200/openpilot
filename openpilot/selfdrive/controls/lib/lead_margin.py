"""Deceleration trim for sustained, same-lane radar following."""
import math

from openpilot.selfdrive.car.parallax_auto import REQUESTS


class LeadMargin:
  def __init__(self):
    self.clear()

  def clear(self):
    self.track = self.last = None
    self.age = self.trim = 0.

  def step(self, now, target, enabled, lead, ego, desired):
    if not (enabled and lead.status and lead.radar and lead.radarTrackId >= 0 and
            all(map(math.isfinite, (now, target, ego, desired, lead.dRel, lead.vRel, lead.yRel))) and
            4. < ego < 22. and 3. < lead.dRel < 55. and 4. < desired < 65. and abs(lead.yRel) < 1.2):
      self.clear()
      return target
    if self.track != lead.radarTrackId or self.last is None or not 0 < now - self.last <= .15:
      self.clear()
      self.last, self.track = now, lead.radarTrackId
      return target
    dt = now - self.last
    self.last = now
    self.age += dt
    # Qualify the track first, then correct its current closing deficit.
    deficit = max(0., desired - lead.dRel - .25)
    closing = max(0., -lead.vRel - .20)
    request = 0.
    if self.age >= .5 and target < 0.:
      request = min(.45, .105 * deficit, .75 * closing) * min(1., max(0., (target + 1.8) / .8))
    self.trim = max(self.trim - .55 * dt, min(request, self.trim + .35 * dt))
    if target >= 0.:
      self.trim = 0.
      return target
    return min(target, max(-1.8, target - self.trim))

  def apply(self, sm, now, target, desired, enabled, minimum):
    # A stale car, controller or radar message must never authorize a new adjustment.
    if not enabled or not math.isfinite(minimum):
      self.clear()
      return target
    cs = sm['carState']
    radar = sm['radarState']
    errors = radar.radarErrors
    eligible = (
      cs.canValid and not cs.canTimeout and not cs.standstill and str(cs.gearShifter) == 'drive'
      and not (cs.leftBlinker or cs.rightBlinker or cs.gasPressed or cs.brakePressed or cs.regenBraking
               or cs.parkingBrake or cs.brakeHoldActive or cs.softHoldActive or cs.cruiseCancelState
               or cs.stockAeb or cs.stockFcw)
      and cs.activateCruise >= 0 and not cs.carrotCruise and cs.parallaxAutoState not in REQUESTS
      and not (errors.canError or errors.radarFault or errors.wrongConfig or errors.radarUnavailableTemporary)
      and sm['carControl'].longActive and not sm['carControl'].actuators.parallaxActive
      and sm['selfdriveState'].enabled
      and all(sm.valid[name] and sm.alive[name] and sm.logMonoTime[name] > 0
              and 0 <= now - sm.logMonoTime[name]*1e-9 < .15
              for name in ('carState', 'carControl', 'radarState', 'controlsState', 'selfdriveState'))
    )
    proposed = self.step(now, target, eligible, radar.leadOne, cs.vEgo, desired)
    return min(target, max(minimum, proposed))
