"""Mode 5 queue departure through the stopping filter, LongControl and SCC fields."""
from types import SimpleNamespace as NS
import unittest

from openpilot.selfdrive.controls.lib.longitudinal_mode import ModelLongitudinal
from openpilot.selfdrive.controls.tests import test_pv5_queue_start as queue


class TestPv5EnforcementQueue(unittest.TestCase):
  advance = queue.TestPv5QueueStart.advance
  confirm_queue = queue.TestPv5QueueStart.confirm_queue
  assert_release = queue.TestPv5QueueStart.assert_release
  assert_interlocked = queue.TestPv5QueueStart.assert_interlocked

  def setUp(self):
    queue.TestPv5QueueStart.setUp(self)
    f = self.f
    f.selector = ModelLongitudinal(145, enforcement=True, queue_start=True)
    f.plan.longitudinalControlMode = 5
    f.sm["carrotMan"] = NS(modelPlusNavKph=20, modelPlusNavDecel=1.9, desiredSpeed=5)
    for table in (f.sm.seen, f.sm.valid, f.sm.alive):
      table["carrotMan"] = True

  def test_same_lead_releases_stop_and_bridges_the_filter_until_expiry(self):
    for native, stop, source, traffic in ((.1, True, "lead0", 0), (0., False, "cruise", 2)):
      with self.subTest(native=native, stop=stop, source=source):
        self.setUp()
        self.confirm_queue(native, stop, source, traffic)
        f = self.f
        self.assertEqual(f.selector.mode, 5)
        self.assertIsNone(f.selector.plus)
        self.assert_release(self.advance())
        self.assertEqual(f.plan.modelPlusGoTrack, f.lead.radarTrackId)
        self.assertAlmostEqual(self.chosen.aTarget, .4)
        f.plan.aTarget = .2
        for _ in range(20):
          self.assert_release(self.advance())
          self.assertEqual(f.plan.modelPlusGoTrack, -1)
          self.assertAlmostEqual(self.chosen.aTarget, .2)
        f.assert_stop_request(self.advance())
        self.assertFalse(f.selector.resume_allowed)

  def test_model_catches_up_with_its_own_request(self):
    self.confirm_queue()
    f = self.f
    self.assert_release(self.advance())
    self.assert_release(self.advance())
    f.lead.dRel += .2
    f.action.shouldStop = False
    self.assertEqual(self.advance()["StopReq"], 0)
    self.assertEqual(self.chosen.aTarget, f.action.desiredAcceleration)
    self.assertEqual(self.chosen.vTargetNow, f.cs.vEgo)
    f.cs.vEgoRaw, f.cs.vEgo, f.cs.standstill = .2, .15, False
    self.assertEqual(self.advance()["StopReq"], 0)
    self.assertEqual(self.chosen.aTarget, f.action.desiredAcceleration)

  def test_stale_unready_or_conflicting_evidence_cannot_release_or_extend_departure(self):
    cases = (
      ("plan", "modelPlusReady", False),
      ("plan", "longitudinalControlMode", 4),
      ("plan", "longitudinalPlanSource", "e2e"),
      ("plan", "shouldStop", True),
      ("plan", "fcw", True),
      ("plan", "signalAssistAction", 1),
      ("plan", "allowThrottle", False),
      ("plan", "allowBrake", False),
      ("plan", "aTarget", float("nan")),
      ("plan", "vTargetNow", float("inf")),
      ("plan", "jTargetNow", float("nan")),
      ("plan", "speeds", [0., .1]),
      ("cs", "stockAeb", True),
      ("cs", "stockFcw", True),
      ("cs", "softHoldActive", 1),
      ("cs", "vEgoRaw", .2),
      ("lead", "modelProb", .2),
      ("lead", "cutOutConfidence", .1),
      ("lead", "radar", False),
      ("lead", "dRel", 12.01),
      ("lead", "vRel", 0.),
      ("radar", "radarErrors", NS(canError=True)),
      ("lead", "status", False),
      ("lead", "radarTrackId", 43),
      ("radar", "pv5LeadAmbiguous", True),
      ("radar", "leadCutInRisk", NS(status=True)),
      ("radar", "leadTwo", NS(status=True, radar=False, dRel=2.)),
      ("action", "desiredAcceleration", -.01),
      ("action", "desiredVelocity", 0.),
      ("plan", "trafficState", 1),
      ("plan", "signalObservationColor", 1),
    )
    for entered in (False, True):
      for component, field, value in (*cases, ("time", "age", 250_000_000)):
        with self.subTest(entered=entered, component=component, field=field):
          self.setUp()
          self.confirm_queue()
          f = self.f
          if entered:
            self.assert_release(self.advance())
          if component != "time":
            setattr(getattr(f, component), field, value)
          f.assert_stop_request(self.advance(radar_age_ns=value if component == "time" else 0))
          self.assertFalse(f.selector.resume_allowed)
          if component == "action" and field == "desiredAcceleration":
            self.assertLessEqual(self.chosen.aTarget, value)

  def test_driver_override_keeps_stock_plan_and_no_queue_authorization(self):
    self.confirm_queue()
    f = self.f
    self.assert_release(self.advance())
    f.cs.gasPressed = True
    self.advance()
    self.assertIs(self.chosen, f.plan)
    self.assertFalse(f.selector.resume_allowed)

  def test_filtered_residual_requires_zero_wheel_speeds_and_no_hold(self):
    for blocked in (None, "wheel", "hold"):
      with self.subTest(blocked=blocked):
        self.setUp()
        self.confirm_queue()
        f = self.f
        f.cs.vEgo = -.0011
        if blocked == "wheel":
          f.cs.wheelSpeeds.fl = .001
        elif blocked == "hold":
          f.cs.brakeHoldActive = True
        fields = self.advance()
        if blocked is None:
          self.assert_release(fields)
        elif blocked == "hold":
          self.assert_interlocked(fields)
        else:
          self.assertFalse(f.selector.resume_allowed)
          self.assertLessEqual(fields["aReqRaw"], 0.)

  def test_does_not_borrow_launch_acceleration_while_moving(self):
    self.confirm_queue(0., False)
    f = self.f
    f.cs.standstill, f.cs.vEgo, f.cs.vEgoRaw = False, .2, .2
    fields = self.advance()
    self.assertEqual(self.chosen.aTarget, 0.)
    self.assertEqual(self.chosen.vTargetNow, f.cs.vEgo)
    self.assertFalse(f.selector.resume_allowed)
    self.assertLessEqual(fields["aReqRaw"], 0.)

  def test_departure_obeys_enforcement_bound(self):
    self.confirm_queue()
    f = self.f
    f.sm["carrotMan"].modelEnforcementKph = 1
    f.sm["carrotMan"].modelEnforcementDecel = 1.2
    self.assert_release(self.advance())
    self.assertEqual(f.selector.enforcement_kph, 1)
    self.assertAlmostEqual(self.chosen.aTarget, 1. / 3.6)
    self.assertAlmostEqual(self.limits[1], 1. / 3.6)

  def test_moving_keeps_native_targets_and_only_enforcement_can_cap_them(self):
    f = self.f
    f.cs.standstill, f.cs.vEgo, f.cs.vEgoRaw, f.cs.vCruise = False, 25., 25., 120.
    f.plan.modelPlusReady = False
    f.plan.modelPlusFarLimit = f.plan.modelPlusGapLimit = -.45
    f.plan.fusionLeadAccel, f.plan.fusionLeadPresent = -.7, True
    f.plan.hasLead = f.lead.status = False
    f.plan.aTarget, f.plan.vTargetNow, f.plan.shouldStop = -.8, 24., False
    f.action.desiredAcceleration, f.action.desiredVelocity, f.action.shouldStop = .6, 28., False
    self.advance()
    self.advance()
    self.assertEqual((self.chosen.aTarget, self.chosen.vTargetNow), (.6, 25.))
    self.assertEqual(f.selector.enforcement_kph, 0)
    f.sm["carrotMan"].modelEnforcementKph = 60
    f.sm["carrotMan"].modelEnforcementDecel = 1.2
    self.advance()
    self.assertEqual((self.chosen.aTarget, self.chosen.vTargetNow), (-1.2, 25.))
    self.assertEqual(f.selector.enforcement_kph, 60)
    self.assertLessEqual(self.limits[1], 0.)
    self.assertFalse(f.selector.resume_allowed)

  def test_scope_and_reset_on_disengagement(self):
    from openpilot.selfdrive.controls.tests.test_pv5_enforcement import control
    with self.assertRaises(ValueError):
      ModelLongitudinal(145, queue_start=True)
    self.assertIsNone(ModelLongitudinal(145, enforcement=True).queue)
    self.assertIsNone(ModelLongitudinal(145, plus=True).queue)
    ctrl = control()
    selector = ctrl.f.selector
    self.assertIsNotNone(selector.queue)
    selector.queue.queue_track = selector.queue.released_track = 35
    selector.queue.release_until = ctrl.f.now + 1_000_000_000
    selector.queue.launch_sample = ctrl.f.now, 5.
    ctrl.step(.1, active=False)
    self.assertIsNone(selector.queue.queue_track)
    self.assertEqual(selector.queue.released_track, -1)
    self.assertIsNone(selector.queue.launch_sample)

  def test_negative_speed_residual_preserves_enforcement_ceiling(self):
    self.confirm_queue()
    f = self.f
    f.cs.vEgo = -.0011
    f.sm["carrotMan"].modelEnforcementKph = 1
    f.sm["carrotMan"].modelEnforcementDecel = 1.2
    self.assert_release(self.advance())
    self.assertAlmostEqual(self.limits[1], 1. / 3.6)
    self.assertAlmostEqual(self.chosen.aTarget, 1. / 3.6)
