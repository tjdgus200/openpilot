"""Optional longitudinal lead limit. Adapted from commaai/openpilot v1.0
longitudinal_mpc_lib/long_mpc.py and longitudinal_planner.py (MIT).
Use Carrot's eight-parameter solver with a separate warm start. Never feed
the experimental solution back into Carrot's FCW or fallback trajectories.
"""
import math
import numpy as np

from openpilot.selfdrive.modeld.constants import ModelConstants
from openpilot.selfdrive.controls.lib.longitudinal_mode import FORWARD_GEARS, MAX_AGE_NS, cruise_ratio

T = np.array(ModelConstants.T_IDXS[:17])
GRID = 10. * (np.arange(13) / 12.) ** 2
DT = np.diff(GRID, prepend=0.)
RESIDUAL = np.exp(-GRID / 2.)
A_MIN, A_MAX = -3.5, 2.0
REQUIRED = ('carState', 'modelV2', 'radarState', 'controlsState', 'selfdriveState')


def integrate(distance, speed, accel):
  v = np.maximum(0., speed + np.cumsum(DT * accel))
  return np.column_stack((distance + np.cumsum(DT * v), v))


def obstacle(xv):
  return xv[:, 0] + xv[:, 1] ** 2 / 5.


def trajectory(lead, vision, ego):
  """v1.0 lead prediction. The second DPath lead has no fixed vision index."""
  d, v, a, tau = lead.dRel, lead.vLead, lead.aLeadK, lead.aLeadTau
  if not (0. < d <= 1000. and -30. <= v <= 150. and math.isfinite(a) and 0. <= tau <= 100.):
    raise ValueError("bad lead")
  d = max(d, .5 * (ego + v) * (ego - v) / (-2. * A_MIN))
  v, a = max(0., v), min(5., max(-10., a))
  ar = a * np.exp(-tau * GRID**2 / 2.)
  radar = integrate(d, v, ar)
  if not (lead.radar and .5 < lead.modelProb <= 1. and vision is not None and
          .5 < vision.prob <= 1. and abs(vision.prob - lead.modelProb) < 1e-4 and
          len(vision.a) == len(ModelConstants.LEAD_T_IDXS) and all(map(math.isfinite, vision.a)) and
          len(vision.x) and len(vision.y) and len(vision.v)):
    return radar, False
  # DPath can promote a different physical track. Reject an inconsistent match.
  x = vision.x[0] - 1.52
  if not (math.isfinite(x) and abs(x - lead.dRel) < max(5., .25 * x) and
          abs(vision.y[0] + lead.yRel) < 2. and abs(vision.v[0] - v) < 10.):
    return radar, False
  am = np.interp(GRID, ModelConstants.LEAD_T_IDXS, np.clip(vision.a, -10., 2.))
  fused = integrate(d, v, np.clip(am + (a - am[0]) * RESIDUAL, -10., np.maximum(ar, 2.)))
  x_obs = d + v*v / (2. * max(-A_MIN, -a))
  w = np.interp(x_obs, [6. + ego**2 / 7., 6.5 + ego**2 / 5.], [1., 0.])
  pessimistic = np.where((obstacle(radar) < obstacle(fused))[:, None], radar, fused)
  return (1. - w) * fused + w * pessimistic, True


class LeadLimit:
  def __init__(self, cp):
    from openpilot.selfdrive.controls.lib.longitudinal_mpc_lib.long_mpc import LongitudinalMpc, T_IDXS
    self.mpc = LongitudinalMpc()
    if not np.allclose(GRID, T_IDXS) or self.mpc.params.shape != (13, 8):
      raise ValueError("incompatible longitudinal MPC")
    self.delay = max(.3, cp.longitudinalActuatorDelay + .05)
    self.models = {}
    self.stamp = 0
    self.result = None
    self.speed = self.accel = 0.

  def remember(self, sm):
    stamp = sm.logMonoTime['modelV2']
    if stamp in self.models:
      return
    model = sm['modelV2']
    if (sm.valid['modelV2'] and len(model.leadsV3) and
        0 < model.timestampEof <= stamp <= model.timestampEof + MAX_AGE_NS):
      self.models[stamp] = (model.timestampEof, model.leadsV3[0])
      if len(self.models) > 4:
        self.models.pop(next(iter(self.models)))

  def invalidate(self):
    if self.stamp:
      self.mpc.reset()
    self.models.clear()
    self.stamp = 0
    self.result = None

  def update(self, sm, now):
    cs, md, rs = sm['carState'], sm['modelV2'], sm['radarState']
    stamp = sm.logMonoTime['radarState']
    faults = rs.radarErrors
    if faults.canError or faults.radarFault or faults.wrongConfig or faults.radarUnavailableTemporary:
      return self.invalidate()
    if not (sm.all_checks(list(REQUIRED)) and
            all(0 < sm.logMonoTime[k] <= now <= sm.logMonoTime[k] + MAX_AGE_NS for k in REQUIRED) and
            0 < md.timestampEof <= sm.logMonoTime['modelV2'] <= now <= md.timestampEof + MAX_AGE_NS and
            0 < rs.mdMonoTime <= stamp <= now <= rs.mdMonoTime + MAX_AGE_NS and stamp >= self.stamp and
            cs.canValid and not cs.canTimeout and str(cs.gearShifter) in FORWARD_GEARS and
            0. <= cs.vEgo <= 100. and math.isfinite(cs.aEgo) and md._has('action') and
            math.isfinite(md.action.desiredAcceleration) and 0. < cs.vCruise < 255. and .5 < cruise_ratio(cs) <= 1.5):
      return self.invalidate()
    # A plan computed while the driver overrides must not become a new
    # brake command on the first control tick after pedal release.
    overridden = (not sm['selfdriveState'].active or cs.gasPressed or cs.brakePressed or
                  cs.softHoldActive or cs.carrotCruise or str(sm['controlsState'].longControlState) == 'off')
    if stamp == self.stamp:
      if overridden:
        self.result = None
      return
    if self.stamp and stamp - self.stamp > MAX_AGE_NS:
      self.invalidate()
      self.remember(sm)
    m = self.mpc
    reset = not self.stamp or overridden
    if reset:
      self.speed, self.accel = cs.vEgo, float(np.clip(cs.aEgo, A_MIN, A_MAX))
    self.speed = max(0., self.speed + (cs.vEgo - self.speed) * .05 / 2.05)
    eof, vision = self.models.get(rs.mdMonoTime, (0, None))
    if now - eof > MAX_AGE_NS or rs.pv5LeadAmbiguous:
      vision = None
    candidates = []
    matched = False
    for lead, visual in ((rs.leadOne, vision), (rs.leadTwo, None)):
      if lead.status:
        try:
          xv, used = trajectory(lead, visual, self.speed)
        except ValueError:
          return self.invalidate()
        candidates.append(obstacle(xv))
        matched |= used
    limit, stop = A_MAX, False
    if candidates:
      aggressive = str(sm['selfdriveState'].personality) == 'aggressive'
      factor = .5 if aggressive else 1.
      m.set_cost_weights([3., 0., 0., 0., 0. if reset or cs.standstill else 200. * factor, 5. * factor],
                         [1e6, 1e6, 1e6, 100.])
      m.set_cur_state(self.speed, self.accel)
      m.params[:] = (A_MIN, A_MAX, 0., 0., 1.25 if aggressive else 1.45, .75, 2.5, 6.)
      m.params[:, 2] = np.minimum.reduce(candidates)
      m.params[:, 3] = m.prev_a
      m.run()
      if not m.last_solve_ok or not np.isfinite(m.x_sol).all():
        return self.invalidate()
      speeds = np.interp(T, GRID, m.v_solution)
      limit = float(np.clip(2. * (np.interp(self.delay, T, speeds) - speeds[0]) / self.delay - m.a_solution[0], A_MIN, A_MAX))
      stop = cs.vEgo < .3 and limit < .1
    elif self.result is not None and self.result[3]:
      m.reset()

    cap = max(-.5, cs.vCruise * min(1., cruise_ratio(cs)) / 3.6 - cs.vEgo)
    target = max(A_MIN, min(cap, limit, md.action.desiredAcceleration))
    self.speed += .025 * (target + self.accel)
    self.accel = target
    self.stamp = stamp
    source = min(rs.mdMonoTime, eof) if matched else rs.mdMonoTime
    self.result = None if overridden else (source, limit, stop, bool(candidates), matched)

  def publish(self, plan):
    if self.result is not None:
      (plan.fusionLeadSourceTime, plan.fusionLeadAccel, plan.fusionLeadStop,
       plan.fusionLeadPresent, plan.fusionLeadMatched) = self.result
