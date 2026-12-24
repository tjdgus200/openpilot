"""Short-gap queue comfort preferences. Never generate a launch or cancel a stop."""
import math

from openpilot.cereal import log
from openpilot.selfdrive.carrot.lead_entry import fresh


class QueueFollow:
  def __init__(self):
    self.reset()

  def reset(self):
    self.track = -1
    self.last_time = None
    self.distance = 0.
    self.slow_time = 0.
    self.relief = 0.

  def update_from_plan(self, sm, carrot, now, *, enabled, stopping):
    cs, radar = sm['carState'], sm['radarState']
    errors = radar.radarErrors
    enabled = (
      enabled and carrot.leadAccelResponse == 5 and sm['selfdriveState'].personality == log.LongitudinalPersonality.aggressive
      and not carrot.lane_change_active and sm['carControl'].longActive and not carrot.soft_hold_active
      and cs.gearShifter == 'drive' and not (cs.stockAeb or cs.stockFcw or cs.regenBraking)
      and not (radar.leadTwo.status or radar.leadCutInRisk.status or radar.leadsCutIn)
      and carrot.stop_dist >= 1000. and carrot.v_cruise > 0. and carrot.xState.name == 'lead'
      and not carrot.carrot_stay_stop and carrot.user_stop_distance < 0
      and not carrot.prepare_control_active and not (carrot.start_decision and carrot.start_decision.hold)
      and carrot.signal_observation_color not in (1, 3)
      and sm.all_checks(service_list=['carControl', 'carState', 'radarState', 'modelV2', 'controlsState', 'selfdriveState'])
      and fresh(sm, 'radarState', now) and fresh(sm, 'carState', now)
      and not (errors.canError or errors.radarFault or errors.wrongConfig or errors.radarUnavailableTemporary)
    )
    return self.update(cs, radar.leadOne, sm.logMonoTime['radarState'] * 1e-9, carrot.stop_distance,
                       enabled=enabled, stopping=stopping)

  def update(self, cs, lead, now, stop_distance, *, enabled, stopping):
    """Return the rolling comfort distance adjustment in metres."""
    if (not enabled or not lead.status or not lead.radar or lead.radarTrackId < 0
        or not all(map(math.isfinite, (cs.vEgo, cs.aEgo, lead.vLead, lead.vRel, lead.aLeadK,
                                      lead.dRel, stop_distance, now)))
        or not 0. < now or cs.gasPressed or cs.brakePressed or cs.softHoldActive
        or cs.brakeHoldActive or cs.parkingBrake or not cs.canValid
        or not -0.1 <= cs.vEgo < 2.3 or not 0. < lead.dRel < 12. or not 0. < stop_distance):
      self.reset()
      return 0.

    dt = now - self.last_time if self.last_time is not None else 0.
    if (self.track != lead.radarTrackId or not 0. < dt <= .15
        or abs(lead.dRel - self.distance - lead.vRel * dt) > .45):
      self.reset()
      self.track = lead.radarTrackId
      dt = 0.
    self.last_time, self.distance = now, lead.dRel
    self.slow_time += dt
    if stopping or cs.standstill:
      self.relief = 0.
      return 0.

    # Distinguish sustained crawling from the last metres of a faster approach.
    # Change only the lead cost. Do not spend this preference on a stopped
    # object, hard braking, a short gap, or when closing appreciably.
    v = cs.vEgo
    if (self.slow_time < 2. or v <= .1 or lead.vLead <= .1 or lead.vLead > 2.5
        or cs.aEgo < -.6 or lead.aLeadK < -.5 or lead.vRel < -.45):
      self.relief = 0.
    else:
      weight = min(1., (v - .1) / .3, (2.3 - v) / 1.3, (lead.vLead - .1) / .3)
      target = min(.5 * weight, stop_distance - 4.5, lead.dRel - stop_distance + min(0., lead.vRel))
      self.relief = max(0., min(self.relief + .25 * dt, target))
    return self.relief
