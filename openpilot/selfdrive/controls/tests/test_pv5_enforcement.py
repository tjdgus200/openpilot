"""Mode 5 native and camera/section behavior outside the PV5 queue assist."""
import math
from types import SimpleNamespace as NS
import unittest

from openpilot.selfdrive.controls.lib.longitudinal_mode import ModelLongitudinal, read_longitudinal_mode
from openpilot.selfdrive.controls.lib.tests import test_native_plus_nav as nav
from openpilot.selfdrive.controls.tests import test_pv5_model_brake as brake


def control(mode=5, message=None):
  ctrl = brake.TestPv5ModelBrake()
  ctrl.setUp()
  f = ctrl.f
  f.selector = ctrl.controls.model_long = ModelLongitudinal(145, enforcement=mode == 5, queue_start=mode == 5)
  f.plan.longitudinalControlMode = mode
  # These would restrict mode 4 if accidentally enabled.
  f.plan.modelPlusReady = False
  f.plan.modelPlusFarLimit = f.plan.modelPlusGapLimit = -.45
  f.plan.fusionLeadAccel = -.7
  f.plan.fusionLeadPresent = True
  f.plan.modelPlusGoTrack = 42
  f.sm['carrotMan'] = message if message is not None else NS(modelPlusNavKph=40, modelPlusNavDecel=1.9, desiredSpeed=15)
  for table in (f.sm.valid, f.sm.alive, f.sm.seen):
    table['carrotMan'] = True
  f.sm.recv_time = {'carrotMan': f.now * 1e-9}
  ctrl.step(0.)
  return ctrl


def camera(kph=60, decel=1.2):
  return NS(modelEnforcementKph=kph, modelEnforcementDecel=decel, desiredSpeed=5,
            modelPlusNavKph=20, modelPlusNavDecel=1.9)


class TestEnforcement(unittest.TestCase):
  def test_latch_and_scope(self):
    base = dict(brand='hyundai', carFingerprint='KIA_PV5', openpilotLongitudinalControl=True, notCar=False, passive=False)
    for override in ({}, {'brand': 'mock'}, {'carFingerprint': 'OTHER'}, {'passive': True}, {'notCar': True},
                     {'openpilotLongitudinalControl': False}):
      cp = NS(**(base | override))
      self.assertEqual(read_longitudinal_mode(cp, NS(get=lambda _: 5)), 1 if override else 5)
    for value in (True, '5', 5., -5, 6, None):
      self.assertEqual(read_longitudinal_mode(NS(**base), NS(get=lambda _: value)), 1)
    self.assertEqual(ModelLongitudinal(145, enforcement=True).mode, 5)
    for other in ({'plus': True}, {'fusion': True}):
      with self.assertRaises(ValueError):
        ModelLongitudinal(145, enforcement=True, **other)

  def test_native_parity_without_enforcement(self):
    for stop in (False, True):
      a, b = control(3), control()
      self.assertIsNone(b.f.selector.plus)
      self.assertFalse(b.f.selector.fusion)
      for speed in (0., 3., 15., 25., 30., 31.):
        for request in (-3., -.8, 0., .4, 1., 3.):
          outputs = []
          for c in (a, b):
            f = c.f
            f.cs.vEgo = f.cs.vEgoRaw = speed
            f.cs.standstill = speed == 0.
            f.action.shouldStop = stop
            f.sm.recv_time['carrotMan'] = f.now * 1e-9
            result = c.step(request)
            outputs.append((vars(result), f.selector.resume_allowed, c.controls.model_selected))
          self.assertEqual(*outputs)
          self.assertEqual(b.f.selector.enforcement_kph, 0)

  def test_producer_to_actual_controller(self):
    for scenario, want, kph in [
        ({'sdi': 60.}, -1.2, 60), ({'section': 75.}, -1.2, 75), ({'stock': 50.}, -1.2, 50),
        ({'rear': 58., 'sdi': 25., 'speed_type': 22}, -1.2, 58),
        ({'school': 30., 'bump': 15., 'road': 50.}, .6, 0), ({'sdi': 25., 'speed_type': 22}, .6, 0),
        ({'sdi': 60., 'gas_override': True}, .6, 0), ({'sdi': 60., 'fresh': False}, .6, 0)]:
      with self.subTest(scenario=scenario):
        packet, _, _ = nav.publish_nav(**scenario)
        c = control(message=packet)
        out = c.step(.6)
        self.assertEqual((out.aTarget, out.accel), (want, want))
        self.assertEqual(c.f.selector.enforcement_kph, kph)
        self.assertTrue(c.controls.model_selected)
        self.assertFalse(c.f.selector.limited)
        if kph:
          self.assertLessEqual(out.jerk, 0.)
          self.assertFalse(c.f.selector.resume_allowed)

  def test_speed_margin_stronger_braking_and_vehicle_bounds(self):
    for kph, decel, request, lower, want in [
        (92, 1., 1., -4., 92./3.6-25.), (60, 4., .4, -4., -2.), (60, 1.2, -2.7, -4., -2.7),
        (60, 1.2, .5, -.75, -.75), (90, 1., .4, -4., 0.), (110, 1., .4, -4., .4)]:
      c = control(message=camera(kph, decel))
      out = c.step(request, lower=lower)
      self.assertAlmostEqual(out.aTarget, want)
      self.assertAlmostEqual(out.accel, want)
    c = control(message=camera(95))
    c.f.cs.vCluRatio = .9
    self.assertAlmostEqual(c.step(.6).aTarget, -1.2)

  def test_immediate_expiry_missing_old_and_invalid_packets(self):
    for message in (NS(modelPlusNavKph=50, modelPlusNavDecel=1.), camera(0), camera(250), camera(108),
                    camera(decel=math.inf), camera(decel=math.nan), camera(decel=0.)):
      c = control(message=message)
      self.assertEqual(c.step(.45).aTarget, .45)
      self.assertEqual(c.f.selector.enforcement_kph, 0)
    for field, value in (('seen', False), ('valid', False), ('alive', False), ('recv_time', 0.), ('recv_time', 5.),
                         ('logMonoTime', 1), ('logMonoTime', 9_000_000_000)):
      c = control(message=camera())
      f = c.f
      self.assertEqual(c.step(.45).aTarget, -1.2)
      getattr(f.sm, field)['carrotMan'] = value
      target, _, selected = f.selector.longitudinal(f.sm, f.now, False, (-3.5, 2.))
      self.assertTrue(selected)
      self.assertEqual((target.aTarget, f.selector.enforcement_kph), (.45, 0))

  def test_driver_fallback_stop_and_mismatched_planner(self):
    for attr in ('gasPressed', 'brakePressed', 'softHoldActive', 'carrotCruise'):
      c = control(message=camera())
      c.step(.4)
      f = c.f
      setattr(f.cs, attr, True)
      self.assertIsNone(f.selector.longitudinal(f.sm, f.now, False, (-3., 2.)))
      self.assertEqual(f.selector.enforcement_kph, 0)
    c = control(message=camera())
    f = c.f
    c.step(.4)
    self.assertIsNone(f.selector.longitudinal(f.sm, f.now, True, (-3., 2.)))
    f.plan.longitudinalControlMode = 3
    self.assertIsNone(f.selector.longitudinal(f.sm, f.now, False, (-3., 2.)))
    f.plan.longitudinalControlMode = 5
    f.plan.shouldStop = True
    self.assertIsNone(f.selector.longitudinal(f.sm, f.now, False, (-3., 2.)))
    f.plan.shouldStop = False
    f.plan.fcw = True
    self.assertFalse(f.selector.longitudinal(f.sm, f.now, False, (-3., 2.))[2])
    f.plan.fcw = False
    f.action.shouldStop = True
    plan, bounds, selected = f.selector.longitudinal(f.sm, f.now, False, (-3., 2.))
    self.assertTrue(plan.shouldStop and selected)
    self.assertLessEqual(bounds[1], 0.)
    self.assertFalse(f.selector.resume_allowed)
    self.assertFalse(f.selector.longitudinal(f.sm, f.now + 201_000_000, False, (-3., 2.))[2])
