"""Common longitudinal mode admission, fallback, stop and controller target contract."""
from types import SimpleNamespace as NS
import unittest

from openpilot.selfdrive.controls.lib.longitudinal_mode import ModelLongitudinal, read_longitudinal_mode


class Messages(dict):
  good = True

  def all_checks(self, keys):
    return self.good


class TestModelLongitudinal(unittest.TestCase):
  def setUp(self):
    self.selector = ModelLongitudinal(145)
    self.action = NS(desiredCurvature=.001, desiredAcceleration=-.8, desiredVelocity=35., shouldStop=False)
    self.cs = NS(gearShifter='drive', canValid=True, canTimeout=False, vCruise=100., vCluRatio=1., vEgo=10., standstill=False,
                 gasPressed=False, brakePressed=False, softHoldActive=0, carrotCruise=0, stockAeb=False, stockFcw=False)
    self.plan = NS(longitudinalControlMode=3, fcw=False, signalAssistAction=0, allowBrake=True, allowThrottle=True, shouldStop=False)
    self.model = NS(action=self.action, _has=lambda key: key == 'action', frameId=0)
    self.sm = Messages(modelV2=self.model, carState=self.cs, longitudinalPlan=self.plan, selfdriveState=NS(active=True),
                       radarState=NS(), driverMonitoringState=NS())
    self.now = 1_000_000_000
    self.assertFalse(self.frame())
    self.assertTrue(self.frame())

  def frame(self, delta=50_000_000):
    self.now += delta
    self.sm.logMonoTime = dict.fromkeys(self.sm, self.now)
    self.model.timestampEof = self.now - 45_000_000
    self.plan.modelMonoTime = self.now
    self.model.frameId += 1
    return self.selector.observe(self.sm, self.now)

  def selection(self, forced=False):
    return self.selector.longitudinal(self.sm, self.now, forced, (-4., 2.5))

  def test_velocity_is_not_a_pid_reference(self):
    target, limits, direct = self.selection()
    self.assertTrue(direct)
    self.assertEqual((target.vTargetNow, target.aTarget, target.shouldStop), (10., -.8, False))
    self.assertEqual(limits, (-4., 0.))
    self.assertEqual(target.cruiseCoastingPercent, 0)

  def test_jerk_and_clock(self):
    self.action.desiredAcceleration = -.7
    self.assertTrue(self.frame())
    self.assertAlmostEqual(self.selection()[0].jTargetNow, 2.)
    self.assertTrue(self.selector.observe(self.sm, self.now + 10_000_000))
    self.assertAlmostEqual(self.selection()[0].jTargetNow, 2.)
    self.action.desiredAcceleration = -8.
    self.frame()
    self.assertEqual(self.selection()[0].jTargetNow, -5.)
    self.assertEqual(self.selection()[0].aTarget, -4.)
    self.assertFalse(self.frame(201_000_000))
    self.assertTrue(self.frame())

  def test_discontinuous_or_invalid_model(self):
    for key in ('desiredVelocity', 'desiredAcceleration'):
      for bad in (float('inf'), float('nan')):
        original = getattr(self.action, key)
        setattr(self.action, key, bad)
        self.assertFalse(self.frame())
        self.assertEqual(self.selection()[1:], ((-4., 0.), False))
        setattr(self.action, key, original)
        self.assertFalse(self.frame())
        self.assertTrue(self.frame())
    self.model._has = lambda _: False
    self.assertFalse(self.frame())

  def test_duplicate_and_reverse(self):
    self.model.frameId -= 1
    self.assertFalse(self.frame())
    self.sm.logMonoTime['modelV2'] -= 100_000_000
    self.assertFalse(self.selector.observe(self.sm, self.now))

  def test_stale_or_future_inputs(self):
    for k in self.sm:
      for delta in (-201_000_000, 1):
        self.sm.logMonoTime[k] = self.now + delta
        self.assertEqual(self.selection()[1:], ((-4., 0.), False))
        self.sm.logMonoTime[k] = self.now
    self.plan.modelMonoTime -= 201_000_000
    self.assertEqual(self.selection()[1:], ((-4., 0.), False))
    self.cs.standstill = True
    self.assertTrue(self.selection()[0].shouldStop)
    self.model.timestampEof -= 200_000_000
    self.assertFalse(self.selector.observe(self.sm, self.now))

  def test_driver_and_departure_veto(self):
    self.assertIsNone(self.selection(True))
    for k in ('brakePressed', 'gasPressed', 'carrotCruise', 'softHoldActive'):
      setattr(self.cs, k, True)
      self.assertIsNone(self.selection())
      setattr(self.cs, k, False)
    self.plan.signalAssistAction = 1
    self.assertIsNone(self.selection())
    self.plan.signalAssistAction = 0
    self.plan.shouldStop = True
    self.assertIsNone(self.selection())
    self.action.shouldStop = True
    self.assertTrue(self.selection()[0].shouldStop)
    self.assertLessEqual(self.selection()[1][1], 0.)

  def test_collision_cannot_relax_braking(self):
    for obj, key in [(self.plan, 'fcw'), (self.cs, 'stockAeb'), (self.cs, 'stockFcw')]:
      setattr(obj, key, True)
      plan, limits, direct = self.selection()
      self.assertFalse(direct)
      self.assertIs(plan, self.plan)
      self.assertEqual(limits[1], -.8)
      setattr(obj, key, False)

  def test_speed_ceiling(self):
    self.action.desiredAcceleration = 1.
    self.frame()
    self.cs.vCruise = 36.
    self.assertEqual(self.selection()[0].aTarget, 0.)
    self.cs.vCluRatio = .9
    self.assertEqual(self.selection()[1][1], -.5)
    self.cs.vCruise = 255.
    self.assertEqual(self.selection()[1:], ((-4., 0.), False))

  def test_invalid_state(self):
    for k, value in [('gearShifter', 'reverse'), ('canTimeout', True), ('canValid', False), ('vEgo', float('nan'))]:
      old = getattr(self.cs, k)
      setattr(self.cs, k, value)
      self.assertFalse(self.frame())
      setattr(self.cs, k, old)
    self.sm.good = False
    self.assertFalse(self.frame())

  def test_mode_mismatch_and_resume(self):
    self.plan.longitudinalControlMode = 2
    self.assertIsNone(self.selection())
    self.plan.longitudinalControlMode = 3
    self.action.desiredAcceleration = 1.
    self.frame()
    self.assertTrue(self.selection()[2])
    self.assertTrue(self.selector.resume_allowed)
    self.action.shouldStop = True
    self.assertTrue(self.selection()[0].shouldStop)
    self.assertFalse(self.selector.resume_allowed)

  def test_independent_of_steering_and_optional_ratio(self):
    self.cs.vCluRatio = 0.
    self.action.desiredCurvature = float('nan')
    for gear in ('drive', 'sport', 'eco', 'low', 'brake', 'manumatic'):
      self.cs.gearShifter = gear
      self.assertTrue(self.frame())
      self.assertEqual(self.selection()[0].aTarget, -.8)
    for ratio in (-1., .5, 1.6, float('nan')):
      self.cs.vCluRatio = ratio
      self.assertFalse(self.selection()[2])

  def test_common_mode_scope(self):
    for brand in ('hyundai', 'toyota', 'honda', 'gm', 'ford', 'tesla', 'volkswagen'):
      for steer in ('angle', 'torque'):
        for mode in (None, -1, 0, 1, 2, 3, 4, 5, '2', '4', 2.5, True):
          cp = NS(brand=brand, steerControlType=steer, openpilotLongitudinalControl=True, notCar=False, passive=False)
          params = NS(get=lambda k: mode if k == 'LongitudinalControlMode' else None)
          self.assertEqual(read_longitudinal_mode(cp, params), mode if type(mode) is int and mode in (2, 3, 4) else 1)
          for key in ('openpilotLongitudinalControl', 'notCar', 'passive'):
            setattr(cp, key, not getattr(cp, key))
            self.assertEqual(read_longitudinal_mode(cp, params), 1)
            setattr(cp, key, not getattr(cp, key))
