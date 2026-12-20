"""PV5 longitudinal assist selection and radar DEC. See docs/pv5_radar_dec.md for provenance and differences.

Radar decision policy adapted from sunnypilot 802cfde31625, dec.py and constants.py.
Copyright (c) 2021-, rav4kumar, Haibin Wen and contributors.
This software is licensed under a custom license requiring permission for use.
See docs/pv5_radar_dec_license.md.
"""
import math
from numpy import interp


_SPEED = (0., 10., 20., 30., 40., 50., 55., 60.)
_DISTANCE = (32., 46., 64., 86., 108., 130., 145., 165.)
_INPUTS = ('modelV2', 'radarState', 'liveTracks', 'carState', 'carControl', 'controlsState', 'selfdriveState')
_MAX_AGE_NS = 200_000_000


class _Estimate:
  """Only the estimate and covariance enter the DEC decision."""
  def __init__(self, noise, process, alpha, smoothing):
    self.noise, self.process = noise, process
    self.alpha, self.smoothing = alpha, smoothing
    self.value = None
    self.variance = 1.

  def observe(self, measurement):
    if self.value is None:
      self.value = float(measurement)
    else:
      predicted = self.alpha * self.variance + self.process
      gain = (predicted / (predicted + self.noise)) * (1. - self.smoothing) + self.smoothing * .1
      self.value += gain * (measurement - self.value)
      self.variance = (1. - gain) * predicted
    return self.value


class RadarDecision:
  def __init__(self):
    self.lead = _Estimate(.15, .05, 1.02, .8)
    self.stop = _Estimate(.1, .1, 1.05, .7)
    self.slow = _Estimate(.1, .06, 1.015, .92)
    self.collision = _Estimate(.2, .1, 1.1, .5)
    self.slow_cruise = False
    self.stationary = 0
    self.blended = False
    self.score = [1., 0.]
    self.frames = self.timeout = 0
    self.override = False

  def _select(self, blend, weight, immediate=False):
    if immediate:
      self.override = True
      self.blended, self.frames, self.timeout = blend, 0, 15
    else:
      self.score[blend] = min(1., self.score[blend] + .1 * weight)
      self.score[not blend] = max(0., self.score[not blend] - .05)
      if (blend != self.blended and self.timeout == 0 and (self.frames >= 10 or self.override)
          and self.score[blend] > .6):
        self.blended, self.frames, self.timeout = blend, 0, 15
    self.frames += 1
    self.timeout = max(0, self.timeout - 1)
    if self.frames > 20:
      self.override = False
    self.score[0] *= .98
    self.score[1] *= .98
    return self.blended

  def step(self, speed_kph, cruise_kph, standstill, lead_present, endpoint, crash_count):
    self.stationary = min(20, max(0, self.stationary + (1 if standstill else -1)))
    lead = self.lead.observe(lead_present) > .45
    # Sunny uses the previous filtered MPC collision evidence, not the UI FCW flag.
    collision = (self.collision.value or 0.) > .5
    self.collision.observe(crash_count > 0)
    expected = float(interp(speed_kph, _SPEED, _DISTANCE))
    shortfall = max(0., (expected - endpoint) / expected)
    urgency = self.stop.observe(min(1., 2. * shortfall * (1. + max(speed_kph - 25., 0.) / 80.)))
    slowing = urgency > .3 * .8
    if self.stationary <= 5 and not slowing:
      self.slow_cruise = self.slow.observe(speed_kph <= cruise_kph * 1.025) > .55 * (.8 if self.slow_cruise else 1.1)
    if collision:
      return self._select(True, 1., immediate=True)
    if lead and self.stationary <= 3:
      return self._select(False, 1.)
    if slowing:
      return self._select(True, min(1., urgency * 1.3), immediate=urgency > .7)
    if self.stationary > 3:
      return self._select(True, .9)
    return self._select(False, .8 if self.slow_cruise else .7)


def create_longitudinal_assist(cp, params):
  """Latch a single policy at planner startup, leaving saved child choices intact."""
  if (getattr(cp, 'carFingerprint', None) != 'KIA_PV5' or getattr(cp, 'brand', None) != 'hyundai'
      or getattr(cp, 'notCar', True) or getattr(cp, 'passive', True)
      or not getattr(cp, 'openpilotLongitudinalControl', False) or getattr(cp, 'radarUnavailable', True)
      or not params.get_bool('Pv5LongitudinalAssist') or params.get_int('EnableRadarTracks') not in (1, 2, 3)):
    return None
  if params.get_bool('Pv5ModelRadarAssist'):
    return Pv5ModelRadarAssist()
  return Pv5RadarDec() if params.get_bool('Pv5RadarDec') else None


class _RadarInputs:
  def __init__(self):
    self.reset()

  def reset(self):
    self.last_model = 0
    self.last_radar = 0

  def valid_inputs(self, sm, now_ns, crash_count):
    cs, md, radar = sm['carState'], sm['modelV2'], sm['radarState']
    stamp, radar_stamp = sm.logMonoTime['modelV2'], sm.logMonoTime['radarState']
    errors = radar.radarErrors
    return (sm['carControl'].longActive and cs.canValid and not cs.canTimeout
            and not cs.brakePressed and not cs.gasPressed and str(cs.gearShifter) == 'drive'
            and not (errors.canError or errors.radarFault or errors.wrongConfig or errors.radarUnavailableTemporary)
            and all(sm.valid[k] and sm.alive[k] and 0 < sm.logMonoTime[k] <= now_ns <= sm.logMonoTime[k] + _MAX_AGE_NS
                    for k in _INPUTS)
            and len(md.position.x) == 33 and len(md.orientation.x) == 33
            and all(math.isfinite(x) for x in (cs.vEgo, cs.vCruise, md.position.x[-1], md.action.desiredAcceleration, crash_count))
            and cs.vEgo >= 0 and cs.vCruise >= 0 and stamp >= self.last_model and radar_stamp >= self.last_radar)


class Pv5ModelRadarAssist(_RadarInputs):
  """Limit the moving ACC acceleration target. Keep MPC stop and velocity decisions."""
  def reset(self):
    super().reset()
    self.ready = False

  def update(self, sm, now_ns, crash_count):
    cs = sm['carState']
    if (cs.standstill or cs.vEgo <= 0 or cs.softHoldActive or not sm['selfdriveState'].enabled
        or str(sm['controlsState'].longControlState) != 'pid' or not self.valid_inputs(sm, now_ns, crash_count)):
      self.reset()
      return False
    self.last_model = sm.logMonoTime['modelV2']
    self.last_radar = sm.logMonoTime['radarState']
    self.ready = True
    return True

  def select_target(self, solved, mpc_accel, mpc_stop, action, minimum):
    if not solved or not self.ready or not all(math.isfinite(v) for v in (mpc_accel, minimum, action.desiredAcceleration)):
      self.reset()
      return mpc_accel, mpc_stop
    return min(mpc_accel, max(minimum, action.desiredAcceleration)), mpc_stop


class Pv5RadarDec(_RadarInputs):
  def reset(self):
    super().reset()
    self.policy = None

  def select_target(self, solved, mpc_accel, mpc_stop, action, minimum):
    if not solved:
      self.reset()
    if self.policy is None or not self.policy.blended:
      return mpc_accel, mpc_stop
    return min(mpc_accel, max(minimum, action.desiredAcceleration)), mpc_stop or action.shouldStop

  def update(self, sm, now_ns, crash_count):
    cs, md, radar = sm['carState'], sm['modelV2'], sm['radarState']
    stamp, radar_stamp = sm.logMonoTime['modelV2'], sm.logMonoTime['radarState']
    if not sm['selfdriveState'].experimentalMode or not self.valid_inputs(sm, now_ns, crash_count):
      self.reset()
      return False
    if self.policy is None or stamp - self.last_model > _MAX_AGE_NS:
      self.policy = RadarDecision()
    if stamp != self.last_model:
      self.last_model, self.last_radar = stamp, radar_stamp
      self.policy.step(cs.vEgo * 3.6, cs.vCruise, cs.standstill, radar.leadOne.status, md.position.x[-1], crash_count)
    return self.policy.blended
