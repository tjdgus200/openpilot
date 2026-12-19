"""Exercise Mode 4 stationary braking through the selector, LongControl and SCC."""
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

from openpilot.selfdrive.controls.tests import test_native_plus_stop as native_stop


class Pv5StationarySelectorTest(unittest.TestCase):
  def setUp(self):
    self.f = native_stop.NativePlusStopTest()
    self.f.setUp()
    f = self.f
    f.selector.plus.pv5_stationary = True
    f.cs.gearShifter = 'drive'
    f.cs.standstill = False
    f.cs.vEgo = f.cs.vEgoRaw = 110. / 3.6
    f.cs.vCruise = 110.
    f.cs.steeringAngleDeg = 0.
    f.action.desiredAcceleration = 0.
    f.action.desiredVelocity = f.cs.vEgo
    f.action.shouldStop = False
    f.plan.aTarget = -3.
    f.plan.vTargetNow = f.cs.vEgo
    f.plan.speeds = [f.cs.vEgo] * 3
    f.plan.shouldStop = False
    f.plan.fastLeadMask = 1
    f.plan.fastLeadTrackId = 42
    f.lead.dRel = 160.
    f.lead.yRel = 0.
    f.lead.vRel = -f.cs.vEgo
    f.lead.modelProb = .95
    f.lead.cutOutConfidence = 0.
    f.model.meta = NS(desire="none", laneChangeState="off")
    f.model.leadsV3 = [NS(prob=.95, x=[161.52], y=[0.], v=[0.])]
    f.radar.radarErrors.wrongConfig = False
    f.radar.radarErrors.radarUnavailableTemporary = False
    f.radar.leadCutInRisk = NS(status=False)
    f.radar.leadLeft = NS(status=False)
    f.radar.leadRight = NS(status=False)
    for name in ("leadsLeft", "leadsRight", "leadsLeft2", "leadsRight2", "leadsCutIn"):
      setattr(f.radar, name, [])
    f.step()
    f.step()

  def sample(self, **kwargs):
    with patch.object(self.f.long, "update", wraps=self.f.long.update) as update:
      fields = self.f.step(**kwargs)
    return update.call_args.args[2], fields

  def assert_accel(self, expected, **kwargs):
    target, fields = self.sample(**kwargs)
    self.assertAlmostEqual(target.aTarget, expected)
    self.assertFalse(target.shouldStop)
    self.assertEqual((fields["ACCMode"], fields["StopReq"]), (1, 0))
    return fields

  def test_default_zero_and_authorized_brake(self):
    self.assert_accel(0.)
    self.f.plan.modelPlusStationaryDistance = 0.
    self.assert_accel(0.)
    self.f.plan.modelPlusStationaryDistance = 160.
    fields = self.assert_accel(-3.)
    self.assertLess(fields["aReqRaw"], 0.)
    self.assertLess(fields["aReqValue"], 0.)

  def test_other_car_ignores_authorization(self):
    self.f.selector.plus.pv5_stationary = False
    self.f.plan.modelPlusStationaryDistance = 160.
    self.assert_accel(0.)

  def test_stronger_model_braking_retains_priority(self):
    self.f.plan.modelPlusStationaryDistance = 160.
    self.f.action.desiredAcceleration = -3.25
    self.assert_accel(-3.25)

  def test_invalid_authorization_or_evidence_keeps_model_target(self):
    faults = (
      ("plan", "modelPlusStationaryDistance", float("nan")),
      ("plan", "modelPlusStationaryDistance", float("inf")),
      ("plan", "aTarget", 0.),
      ("plan", "aTarget", -4.01),
      ("plan", "longitudinalPlanSource", "e2e"),
      ("plan", "hasLead", False),
      ("plan", "fastLeadMask", 0),
      ("lead", "radar", False),
      ("lead", "vLead", 2.),
      ("lead", "vRel", float("nan")),
      ("radar", "pv5LeadAmbiguous", True),
      ("cs", "leftBlinker", True),
    )
    for owner, attr, value in faults:
      with self.subTest(owner=owner, attr=attr, value=value):
        self.setUp()
        self.f.plan.modelPlusStationaryDistance = 160.
        setattr(getattr(self.f, owner), attr, value)
        self.assert_accel(0.)

  def test_side_identity_vetoes_brake(self):
    side = NS(status=True, radar=True, radarTrackId=42, dRel=160.)
    for name in ("leadLeft", "leadRight", "leadsLeft", "leadsRight",
                 "leadsLeft2", "leadsRight2", "leadsCutIn"):
      with self.subTest(name=name):
        self.setUp()
        f = self.f
        f.plan.modelPlusStationaryDistance = 160.
        setattr(f.radar, name, [side] if name.startswith("leads") else side)
        self.assert_accel(0.)

  def test_stale_radar_preserves_native_fallback(self):
    self.f.plan.modelPlusStationaryDistance = 160.
    self.assert_accel(-3., radar_age_ns=250_000_000)


if __name__ == "__main__":
  unittest.main()
