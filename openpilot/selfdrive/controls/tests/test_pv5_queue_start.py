"""Mode 4 queue departure through the stopping filter, selector, LongControl and SCC fields."""
from copy import deepcopy
import math
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

from openpilot.selfdrive.controls.lib.longitudinal_stopping_lead import StoppingLeadFilter
from openpilot.selfdrive.controls.tests import test_native_plus_stop as fixture


class TestPv5QueueStart(unittest.TestCase):
  def setUp(self):
    f = self.f = fixture.NativePlusStopTest()
    f.setUp()
    f.selector.plus.pv5_queue_start = True
    f.radar.as_builder = lambda: deepcopy(f.radar)
    f.radar.leadCutInRisk = NS(status=False)
    f.lead.modelProb = 1.
    f.lead.cutOutConfidence = f.lead.aLeadK = f.lead.jLead = 0.
    f.plan.trafficState = f.plan.signalObservationColor = 0
    self.filter = StoppingLeadFilter()

  def advance(self, radar_age_ns=0):
    f = self.f
    self.filter.update(f.radar, stopping=f.long.long_control_state == fixture.stock.state.stopping,
                       v_ego=f.cs.vEgo, mono_time_ns=f.now + 50_000_000)
    f.plan.modelPlusGoTrack = self.filter.departed_track
    with patch.object(f.long, "update", wraps=f.long.update) as update:
      fields = f.step(radar_age_ns=radar_age_ns)
    self.chosen, self.limits = update.call_args.args[2:4]
    return fields

  def confirm_queue(self, acceleration=.1, model_stop=True, source="lead0", traffic=0):
    f = self.f
    for _ in range(6):
      f.assert_stop_request(self.advance())
    f.action.desiredAcceleration = acceleration
    f.action.desiredVelocity = 1.
    f.action.shouldStop = model_stop
    f.plan.aTarget, f.plan.vTargetNow, f.plan.jTargetNow = .4, .1, .25
    f.plan.speeds = [0., .1, .8]
    f.plan.shouldStop = False
    f.plan.longitudinalPlanSource = source
    f.plan.trafficState = traffic
    f.lead.vRel = f.lead.vLead = .4
    f.lead.dRel += .15
    for _ in range(2):
      f.assert_stop_request(self.advance())
      self.assertEqual(f.plan.modelPlusGoTrack, -1)

  def assert_release(self, fields):
    f = self.f
    self.assertEqual(f.long.long_control_state, fixture.stock.state.pid)
    self.assertEqual((fields["ACCMode"], fields["StopReq"]), (1, 0))
    self.assertTrue(f.selector.resume_allowed)
    self.assertEqual(self.chosen.vTargetNow, f.plan.vTargetNow)
    self.assertEqual(self.chosen.jTargetNow, f.plan.jTargetNow)
    self.assertGreater(self.chosen.aTarget, 0.)
    self.assertLessEqual(self.chosen.aTarget, f.plan.aTarget)
    self.assertLessEqual(self.limits[1], f.plan.aTarget)
    self.assertGreater(fields["aReqRaw"], 0.)
    self.assertLessEqual(fields["aReqRaw"], f.plan.aTarget + 1e-6)
    self.assertGreater(fields["aReqValue"], 0.)

  def test_carrot_release_and_stopping_filter_bridge(self):
    for native, stop in ((.1, True), (0., False)):
      for source, traffic in (("lead0", 0), ("cruise", 2)):
        with self.subTest(native=native, stop=stop, source=source):
          self.setUp()
          self.confirm_queue(native, stop, source, traffic)
          f = self.f
          self.assert_release(self.advance())
          self.assertEqual(f.plan.modelPlusGoTrack, f.lead.radarTrackId)
          self.assertAlmostEqual(self.chosen.aTarget, .4)
          f.plan.aTarget = .2
          for _ in range(20):
            self.assert_release(self.advance())
            self.assertEqual(f.plan.modelPlusGoTrack, -1)
            self.assertAlmostEqual(self.chosen.aTarget, .2)
          f.assert_stop_request(self.advance())

  def test_borrowing_ends_when_model_catches_up_or_car_moves(self):
    for reason in ("native", "moving"):
      with self.subTest(reason=reason):
        self.setUp()
        self.confirm_queue()
        f = self.f
        self.assert_release(self.advance())
        if reason == "native":
          f.action.shouldStop = False
          self.assertEqual(self.advance()["StopReq"], 0)
          self.assertEqual(self.chosen.aTarget, .1)
          f.action.shouldStop = True
          f.assert_stop_request(self.advance())
        else:
          f.cs.standstill, f.cs.vEgo, f.cs.vEgoRaw = False, .2, .2
          f.assert_stop_request(self.advance())
          self.assertIsNone(f.selector.plus.queue_track)

  def test_speed_ceiling_is_not_raised(self):
    self.confirm_queue()
    self.f.cs.vCruise = .36
    self.assert_release(self.advance())
    self.assertAlmostEqual(self.limits[1], .1)
    self.assertAlmostEqual(self.chosen.aTarget, .1)

  def assert_interlocked(self, fields):
    # AVH, parking brake and nonfinite speed disable Hyundai ACC entirely.
    self.assertEqual(self.f.long.long_control_state, fixture.stock.state.stopping)
    self.assertTrue(self.chosen.shouldStop)
    self.assertLessEqual(self.limits[1], 0.)
    self.assertEqual((fields["ACCMode"], fields["StopReq"], fields["aReqRaw"], fields["aReqValue"]), (0, 0, 0., 0.))

  def test_vetoes_apply_to_first_request_and_handoff(self):
    for stage in ("entry", "handoff"):
      for component, field, value in (
          ("scope", "pv5_queue_start", False), ("action", "desiredAcceleration", -.01), ("action", "desiredVelocity", 0.),
          ("plan", "trafficState", 1), ("plan", "signalObservationColor", 1), ("plan", "signalObservationColor", 3),
          ("plan", "signalAssistAction", 1), ("plan", "signalAssistAction", 2), ("plan", "xState", 5),
          ("cs", "softHoldActive", 1), ("cs", "brakeHoldActive", True), ("cs", "parkingBrake", True),
          ("cs", "vEgoRaw", -.01), ("cs", "vEgoRaw", float("nan")),
          ("radar", "leadTwo", NS(status=True, radar=False, dRel=float("inf"))),
          ("cs", "vEgoRaw", .2), ("cs", "standstill", False), ("cs", "stockAeb", True), ("plan", "fcw", True),
          ("radar", "leadCutInRisk", NS(status=True)), ("radar", "leadTwo", NS(status=True, radar=False, dRel=2.)),
          ("radar", "pv5LeadAmbiguous", True), ("radar", "radarErrors", NS(canError=True)),
          ("lead", "status", False), ("lead", "radar", False), ("lead", "radarTrackId", 43),
          ("lead", "modelProb", .1), ("lead", "cutOutConfidence", .1), ("lead", "vRel", 0.),
          ("plan", "longitudinalPlanSource", "e2e"), ("plan", "shouldStop", True), ("plan", "speeds", [0., .1]),
          ("plan", "aTarget", 0.), ("plan", "aTarget", float("nan")), ("plan", "allowThrottle", False),
          ("plan", "modelPlusReady", False), ("state", "experimentalMode", True), ("time", "age", 250_000_000)):
        with self.subTest(stage=stage, component=component, field=field, value=value):
          self.setUp()
          self.confirm_queue()
          f = self.f
          if stage == "handoff":
            self.assert_release(self.advance())
          if component != "time":
            obj = {"scope": f.selector.plus, "state": f.sm["selfdriveState"]}.get(component, getattr(f, component, None))
            setattr(obj, field, value)
          fields = self.advance(value if component == "time" else 0)
          if field in ("parkingBrake", "brakeHoldActive") or (field == "vEgoRaw" and not math.isfinite(value)):
            self.assert_interlocked(fields)
          else:
            f.assert_stop_request(fields)
          self.assertFalse(f.selector.resume_allowed)

  def test_filtered_speed_residual_requires_actual_stopped_wheels_and_same_lead(self):
    for fault in ("none", "raw", "fl", "fr", "rl", "rr", "reverse", "speed", "other", "lost", "scope"):
      with self.subTest(fault=fault):
        self.setUp()
        self.confirm_queue()
        f = self.f
        f.cs.vEgo = -.0011
        if fault == "raw":
          f.cs.vEgoRaw = .001
        elif fault in ("fl", "fr", "rl", "rr"):
          setattr(f.cs.wheelSpeeds, fault, .001)
        elif fault == "reverse":
          f.cs.gearShifter = "reverse"
        elif fault == "speed":
          f.cs.vEgo = -.0022
        elif fault == "other":
          f.lead.radarTrackId += 1
        elif fault == "lost":
          f.lead.status = False
        elif fault == "scope":
          f.selector.plus.pv5_queue_start = False
        fields = self.advance()
        self.assertEqual(f.selector.ready, fault == "none")
        if fault == "none":
          self.assert_release(fields)
          f.cs.vEgo = -1.e-31
          self.assert_release(self.advance())
        else:
          self.assertFalse(f.selector.resume_allowed)
          self.assertLessEqual(fields["aReqRaw"], 0.)

  def test_one_native_handoff_requires_additional_range_and_time(self):
    for dist, frames, renew in ((.2, 1, False), (.14, 3, False), (.2, 3, True)):
      with self.subTest(dist=dist, frames=frames):
        self.setUp()
        self.confirm_queue()
        f = self.f
        self.assert_release(self.advance())
        until = f.selector.plus.release_until
        for _ in range(frames - 1):
          self.assert_release(self.advance())
        f.lead.dRel += dist
        f.action.shouldStop = False
        self.assertEqual(self.advance()["StopReq"], 0)
        self.assertEqual(self.chosen.aTarget, .1)
        self.assertFalse(f.selector.plus.carrot_launch)
        deadline = f.now + 1_000_000_000 if renew else until
        for _ in range(21):
          f.lead.dRel += .025
          fields = self.advance()
          self.assertEqual(f.selector.plus.release_until, deadline)
          if f.now <= deadline:
            self.assertEqual(fields["StopReq"], 0)
          else:
            f.assert_stop_request(fields)
            break

  def test_native_handoff_does_not_reopen_borrowed_start(self):
    self.confirm_queue()
    f = self.f
    self.assert_release(self.advance())
    self.assert_release(self.advance())
    f.lead.dRel += .25
    f.action.shouldStop = False
    self.assertEqual(self.advance()["StopReq"], 0)
    f.action.shouldStop = True
    f.assert_stop_request(self.advance())
    self.assertFalse(f.selector.resume_allowed)

  def test_residual_cannot_turn_a_zero_speed_target_into_departure(self):
    self.confirm_queue(.2, False)
    f = self.f
    f.cs.vEgo = -.0011
    f.plan.aTarget, f.plan.vTargetNow = -.5, 0.
    f.assert_stop_request(self.advance())
    self.assertFalse(f.selector.resume_allowed)

  def test_zero_model_horizon_never_releases(self):
    self.confirm_queue(0., True)
    self.f.action.desiredVelocity = 0.
    self.f.assert_stop_request(self.advance())

  def test_raw_speed_crossing_after_handoff_does_not_reapply_stop(self):
    self.confirm_queue()
    f = self.f
    self.assert_release(self.advance())
    self.assert_release(self.advance())
    f.lead.dRel += .2
    f.action.shouldStop = False
    self.assertEqual(self.advance()["StopReq"], 0)
    for raw, speed, stopped in ((.106, .059, True), (.2, .08, True), (.12, .08, False), (.2, .15, False)):
      f.cs.vEgoRaw, f.cs.vEgo, f.cs.standstill = raw, speed, stopped
      self.assertEqual(self.advance()["StopReq"], 0)
      self.assertEqual(self.chosen.aTarget, f.action.desiredAcceleration)
      self.assertFalse(f.selector.plus.carrot_launch)

  def test_native_handoff_invalid_raw_speed_or_secondary_blocks(self):
    for fault in ("negative", "nan", "infinite", "secondary"):
      with self.subTest(fault=fault):
        self.setUp()
        self.confirm_queue()
        f = self.f
        self.assert_release(self.advance())
        f.action.shouldStop = False
        self.assertEqual(self.advance()["StopReq"], 0)
        if fault == "secondary":
          f.radar.leadTwo = NS(status=True, radar=False, dRel=float("inf"))
        else:
          f.cs.vEgoRaw = {"negative": -.01, "nan": float("nan"), "infinite": float("inf")}[fault]
        if fault in ("nan", "infinite"):
          self.assert_interlocked(self.advance())
        else:
          f.assert_stop_request(self.advance())
        self.assertFalse(f.selector.resume_allowed)
