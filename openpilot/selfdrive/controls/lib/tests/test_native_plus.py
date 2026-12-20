"""Native-plus constraints with synthetic model, navigation, radar and queue inputs."""
import copy
import math
import unittest
from types import SimpleNamespace as NS

from openpilot.selfdrive.controls.lib.longitudinal_mode import ModelLongitudinal
from openpilot.selfdrive.controls.lib.longitudinal_stopping_lead import StoppingLeadFilter
from openpilot.selfdrive.controls.lib.pv5_far_radar import FarRadarApproach, create_far_radar
from openpilot.selfdrive.controls.tests import test_native_plus_stop as stops
from openpilot.selfdrive.controls.tests import test_pv5_far_radar as samples


class NativePlusTargets(unittest.TestCase):
  def setUp(self):
    f = self.f = stops.NativePlusStopTest()
    f.setUp()
    f.lead.status = f.plan.hasLead = f.plan.shouldStop = f.cs.standstill = f.action.shouldStop = False
    f.cs.vEgo, f.cs.vCruise = 25., 108.
    f.action.desiredAcceleration, f.action.desiredVelocity = .6, 45.
    f.plan.aTarget, f.plan.vTargetNow = -1., 2.
    f.step()
    f.step()

  def choose(self, forced=False):
    f = self.f
    return f.selector.longitudinal(f.sm, f.now, forced, (-3.5, 2.))

  def test_no_intervention_equals_native_model(self):
    f = self.f
    native = ModelLongitudinal(145)
    native.__dict__.update({key: value for key, value in vars(f.selector).items() if key != 'plus'})
    count = 0
    for speed in (1., 5., 14., 25., 30., 33.):
      for a in (-5., -1.4, -.05, 0., .5, 3.):
        for stop in (False, True):
          f.cs.vEgo, f.action.desiredAcceleration, f.action.shouldStop = speed, a, stop
          f.step()
          plus = self.choose()
          f.plan.longitudinalControlMode = 3
          native.observe(f.sm, f.now)
          self.assertEqual(plus, native.longitudinal(f.sm, f.now, False, (-3.5, 2.)))
          self.assertEqual(f.selector.resume_allowed, native.resume_allowed)
          f.plan.longitudinalControlMode = 4
          count += 1
    self.assertEqual(count, 72)

  def test_only_restrict_valid_navigation_and_far_limits(self):
    f = self.f
    f.plan.modelPlusFarLimit = -.35
    self.assertEqual(self.choose()[0].aTarget, -.35)
    f.sm['carrotMan'] = NS(modelPlusNavKph=63, modelPlusNavDecel=1.2, desiredSpeed=10)
    for d in (f.sm.valid, f.sm.alive, f.sm.seen):
      d['carrotMan'] = True
    f.sm.logMonoTime['carrotMan'] = f.now
    f.sm.recv_time['carrotMan'] = f.now * 1e-9
    self.assertEqual(self.choose()[0].aTarget, -1.2)
    self.assertEqual(f.selector.plus.nav_kph, 63)
    f.selector.accel = -2.
    self.assertEqual(self.choose()[0].aTarget, -2.)
    f.cs.vCruise, f.cs.vEgo = 55., 14.
    f.selector.accel = .5
    self.assertEqual(self.choose()[0].aTarget, -.35)
    self.assertEqual(f.selector.plus.nav_kph, 0)
    f.plan.liveTracksMonoTime -= 151_000_000
    self.assertEqual(self.choose()[0].aTarget, .5)

  def test_failures_never_authorize_positive_acceleration(self):
    f = self.f
    for obj, name, bad in [(f.cs, 'stockAeb', True), (f.cs, 'stockFcw', True), (f.plan, 'fcw', True),
                           (f.plan, 'aTarget', math.nan), (f.plan, 'modelPlusReady', False),
                           (f.cs, 'brakeHoldActive', True), (f.cs, 'parkingBrake', True),
                           (f.plan, 'longitudinalControlMode', 3), (f.plan, 'modelMonoTime', 0),
                           (f.plan.deprecated, 'radarStateMonoTime', f.now + 1)]:
      saved = getattr(obj, name)
      setattr(obj, name, bad)
      plan, bounds, selected = self.choose()
      self.assertTrue(math.isfinite(plan.aTarget))
      self.assertFalse(selected or f.selector.resume_allowed)
      self.assertLessEqual(bounds[1], 0.)
      setattr(obj, name, saved)
    self.assertLessEqual(self.choose(True)[1][1], 0.)
    for name in ('gasPressed', 'brakePressed'):
      setattr(f.cs, name, True)
      self.assertIsNone(self.choose())
      self.assertFalse(f.selector.resume_allowed)
      setattr(f.cs, name, False)

  def test_current_lead_veto_and_low_speed_queue(self):
    f = self.f
    f.plan.modelPlusFarLimit = -.4
    f.lead.status = f.plan.hasLead = True
    self.assertEqual(self.choose()[0].aTarget, .6)
    f.cs.vEgo = 4.
    self.assertEqual(self.choose()[0].aTarget, -1.)
    f.selector.accel = -1.7
    self.assertEqual(self.choose()[0].aTarget, -1.7)

  def test_real_filter_through_departure_and_pid_handoff(self):
    f = self.f
    f.setUp()
    f.radar.as_builder = lambda: copy.deepcopy(f.radar)
    f.lead.aLeadK = f.lead.jLead = 0.
    gate = StoppingLeadFilter()
    for i in range(8):
      if i >= 5:
        f.lead.dRel = 4.7
        f.lead.vLead = f.lead.vRel = .5
        f.plan.aTarget = f.action.desiredAcceleration = .4
        f.plan.shouldStop = f.action.shouldStop = False
      gate.update(f.radar, stopping=True, v_ego=0., mono_time_ns=f.now)
      f.plan.modelPlusGoTrack = gate.departed_track
      self.assertEqual(gate.departed_track, -1 if i < 7 else 42)
      self.assertEqual(f.step()['StopReq'], int(i < 7))
    f.plan.modelPlusGoTrack = -1
    self.assertEqual(f.step()['StopReq'], 0)
    for _ in range(20):
      fields = f.step()
    self.assertEqual(fields['StopReq'], 1)


class NativePlusRadar(unittest.TestCase):
  def series(self, lane=1, state=2, measured=True, **kw):
    gate = FarRadarApproach(0., plus=True)
    out = []
    for i in range(23):
      sm, now = samples.inputs(i, action=.4, **kw)
      point = sm['liveTracks'].points[0]
      point.pv5InMyLane, point.trackState, point.measured = lane, state, measured
      self.assertGreaterEqual(gate.limit(sm, now, .4), 0.)
      out.append(gate.ceiling)
      if i == 0:
        self.assertEqual(gate.previous is not None, measured and lane in (1, 2))
    return out

  def test_early_tracking_not_early_braking(self):
    for lane in (1, 2):
      series = self.series(lane=lane)
      self.assertEqual(series[:10], [None]*10)
      self.assertAlmostEqual(series[10], .35)
      self.assertAlmostEqual(series[-1], -.25)
      self.assertTrue(all(abs(a-b) <= .050001 for a, b in zip(series[10:], series[11:])))
    for options in ({'measured': False}, {'lane': 0}, {'lane': 3}, {'state': 1}, {'prob': .09}):
      self.assertEqual(self.series(**options), [None]*23)
    self.assertLess(self.series(prob=.01, corner=True)[-1], 0.)

  def test_moving_range_and_closing_speed(self):
    slow = self.series(moving=20.)[-1]
    fast = self.series(moving=22.)[-1]
    closer = self.series(moving=20., start=125.)[-1]
    self.assertTrue(-.5 <= closer < slow < fast < 0.)

  def test_loss_of_corroboration_or_fcw(self):
    gate = FarRadarApproach(0., plus=True)
    for i in range(23):
      sm, now = samples.inputs(i, action=.2)
      gate.limit(sm, now, .4)
    self.assertLess(gate.ceiling, 0.)
    sm, now = samples.inputs(23, prob=.01, action=.2)
    gate.limit(sm, now, .4)
    self.assertGreaterEqual(gate.ceiling, 0.)
    sm, now = samples.inputs(24, action=.2)
    sm['carState'].stockFcw = True
    gate.limit(sm, now, .4)
    self.assertIsNone(gate.ceiling)

  def test_mode_four_planner_preserves_mpc_and_pv5_scope(self):
    cp = NS(carFingerprint='KIA_PV5', brand='hyundai', openpilotLongitudinalControl=True, passive=False,
            radarUnavailable=False, notCar=False, radarDelay=0.)
    params = NS(get_int=lambda _: 1, get_bool=lambda _: False)
    self.assertIsNone(create_far_radar(cp, params))
    sim = samples.PlannerHandoff()
    sim.setUp()
    sim.plan.control_mode = 4
    sim.plan.far_radar = create_far_radar(cp, params, plus=True)
    for i in range(22):
      self.assertGreaterEqual(sim.run_to_mpc(i)[1], 0.)
    self.assertAlmostEqual(sim.plan.far_radar.ceiling, -.5)
    cp.carFingerprint = 'other'
    self.assertIsNone(create_far_radar(cp, params, plus=True))
