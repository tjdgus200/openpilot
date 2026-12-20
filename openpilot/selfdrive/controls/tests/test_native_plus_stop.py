"""PC coverage from the native-plus selector through the Hyundai SCC StopReq fields."""
from types import SimpleNamespace as NS
import unittest

from openpilot.selfdrive.controls.lib.longitudinal_mode import ModelLongitudinal
from openpilot.selfdrive.controls.tests import test_pv5_stock_follow as stock


class Messages(dict):
  def all_checks(self, services):
    return all(self.valid[service] and self.alive[service] for service in services)


class NativePlusStopTest(unittest.TestCase):
  def setUp(self):
    stock.StockFollowTest.setUp(self)
    self.cs.canTimeout = False
    self.cs.vCruise = 35.
    self.cs.vCluRatio = 1.
    self.cs.standstill = True
    self.cs.carrotCruise = 0
    self.cs.stockFcw = False
    self.cs.stockAeb = False
    self.cs.leftBlinker = self.cs.rightBlinker = False
    self.selector = ModelLongitudinal(145, plus=True)
    self.action = NS(desiredAcceleration=-.5, desiredVelocity=0., shouldStop=True)
    self.model = NS(action=self.action, _has=lambda field: field == "action", frameId=0)
    self.lead = NS(status=True, radar=True, radarTrackId=42, dRel=4.5, vRel=0., vLead=0.)
    self.radar = NS(leadOne=self.lead, leadTwo=NS(status=False), pv5LeadAmbiguous=False,
                    radarErrors=NS(canError=False, radarFault=False, radarUnavailable=False))
    self.plan = NS(
      longitudinalControlMode=4, modelPlusReady=True, modelPlusGoTrack=-1, modelPlusFarLimit=-1.,
      deprecated=NS(radarStateMonoTime=0), liveTracksMonoTime=0, fastLeadMask=0,
      hasLead=True, xState=0, longitudinalPlanSource="lead0", speeds=[0., 0., 0.],
      aTarget=-.5, vTargetNow=0., jTargetNow=0., shouldStop=True,
      fcw=False, signalAssistAction=0, allowBrake=True, allowThrottle=True,
    )
    self.sm = Messages(
      modelV2=self.model, carState=self.cs, longitudinalPlan=self.plan, radarState=self.radar,
      selfdriveState=NS(active=True, enabled=True, experimentalMode=False),
      driverMonitoringState=NS(),
    )
    self.sm.valid = dict.fromkeys(self.sm, True)
    self.sm.alive = dict.fromkeys(self.sm, True)
    self.sm.seen = {}
    self.now = 1_000_000_000

  def step(self, *, radar_age_ns=0):
    self.now += 50_000_000
    self.sm.logMonoTime = dict.fromkeys(self.sm, self.now)
    self.sm.recv_time = dict.fromkeys(self.sm, self.now * 1e-9)
    self.model.timestampEof = self.now - 45_000_000
    self.model.frameId += 1
    self.plan.modelMonoTime = self.now
    self.plan.deprecated.radarStateMonoTime = self.now - radar_age_ns
    self.plan.liveTracksMonoTime = self.plan.deprecated.radarStateMonoTime
    self.radar.mdMonoTime = self.model.timestampEof
    self.sm.logMonoTime["radarState"] = self.plan.deprecated.radarStateMonoTime

    self.selector.observe(self.sm, self.now)
    limits = (-3.5, 2.)
    selected = self.selector.longitudinal(self.sm, self.now, False, limits)
    target, limits, _ = selected if selected is not None else (self.plan, limits, False)
    accel, _, _ = self.long.update(True, self.cs, target, limits, 0., self.radar)
    packer = NS(make_can_msg=lambda _, __, fields: fields)
    scc = NS(out=self.cs, scc_control={"COUNTER": 1}, softHoldActive=self.cs.softHoldActive,
             paddle_button_prev=0, canfdSccHoldActive=True)
    jerk = NS(carrot_cruise=0, jerk_u=2., jerk_l=2.)
    fields, self.value = stock.sender.create_acc_control_scc2(
      packer, NS(ECAN=0), True, self.value, accel,
      self.long.long_control_state == stock.state.stopping, False, 35,
      NS(leadDistanceBars=2), jerk, scc, self.stop,
    )
    return fields

  def assert_stop_request(self, fields):
    self.assertEqual(self.long.long_control_state, stock.state.stopping)
    self.assertEqual((fields["ACCMode"], fields["StopReq"]), (1, 1))
    self.assertLessEqual(fields["aReqRaw"], 0.)
    self.assertLessEqual(fields["aReqValue"], 0.)

  def prepare_departure(self):
    # Two distinct model frames qualify the selector while following a stopped lead.
    self.assert_stop_request(self.step())
    self.assert_stop_request(self.step())
    self.action.desiredAcceleration = .6
    self.action.desiredVelocity = 1.
    self.action.shouldStop = False
    self.plan.aTarget = .5
    self.plan.vTargetNow = .1
    self.plan.speeds = [0., .1, .8]
    self.plan.shouldStop = False
    self.lead.vRel = self.lead.vLead = .4

  def test_confirmed_same_lead_releases_scc_stop(self):
    self.prepare_departure()
    self.assert_stop_request(self.step())

    self.plan.modelPlusGoTrack = self.lead.radarTrackId
    moving = self.step()
    self.assertEqual(self.long.long_control_state, stock.state.pid)
    self.assertEqual((moving["ACCMode"], moving["StopReq"]), (1, 0))
    self.assertGreater(moving["aReqRaw"], 0.)
    self.assertGreater(moving["aReqValue"], 0.)

  def test_lost_replaced_or_stale_lead_does_not_release_scc_stop(self):
    for fault in ("lost", "replaced", "stale"):
      with self.subTest(fault=fault):
        self.setUp()
        self.prepare_departure()
        self.plan.modelPlusGoTrack = self.lead.radarTrackId
        if fault == "lost":
          self.lead.status = self.plan.hasLead = False
        elif fault == "replaced":
          self.lead.radarTrackId += 1
        self.assert_stop_request(self.step(radar_age_ns=250_000_000 if fault == "stale" else 0))

  def test_holds_and_model_stop_win_over_confirmed_departure(self):
    for hold in ("soft_hold", "signal", "model"):
      with self.subTest(hold=hold):
        self.setUp()
        self.prepare_departure()
        self.plan.modelPlusGoTrack = self.lead.radarTrackId
        if hold == "soft_hold":
          self.cs.softHoldActive = 1
        elif hold == "signal":
          self.plan.signalAssistAction = 1
          self.plan.shouldStop = True
          self.plan.aTarget = self.plan.vTargetNow = 0.
        else:
          self.action.shouldStop = True
        self.assert_stop_request(self.step())


if __name__ == "__main__":
  unittest.main()
