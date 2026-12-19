"""PV5 mode 4 PC contracts. The Rust numeric tests run separately in Cargo."""
from types import SimpleNamespace as NS
import math
import unittest

from openpilot.selfdrive.controls.lib.pv5_gap import GapFollower
from openpilot.selfdrive.controls.lib.pv5_far_radar import FarRadarApproach
from openpilot.selfdrive.controls.tests import test_pv5_far_radar as samples
from openpilot.selfdrive.controls.tests import test_native_plus_stop as stops


class GapChecks(unittest.TestCase):
  def setUp(self):
    self.calls = []
    def profile(*args):
      self.calls.append(args)
      return -.12
    self.gate = GapFollower(profile)
    self.far = FarRadarApproach(0., plus=True)

  def data(self, i):
    sm, now = samples.inputs(i, action=.3, moving=21., start=82.)
    sm['selfdriveState'].active = True
    sm['carState'].vCluRatio = 1.
    sm['modelV2'].action.shouldStop = False
    radar = sm['radarState']
    radar.leadCutInRisk = NS(status=False)
    radar.leadOne = NS(status=True, radar=True, radarTrackId=32, modelProb=.8, cutOutConfidence=0.,
                       dRel=sm['liveTracks'].points[0].dRel, vRel=-4.)
    plan = NS(modelPlusReady=True, allowBrake=True, allowThrottle=True, shouldStop=False, fcw=False,
              signalAssistAction=0, hasLead=True, fastLeadMask=1, fastLeadTrackId=32,
              liveTracksMonoTime=sm.logMonoTime['liveTracks'], longitudinalPlanSource='lead0',
              tFollow=1.56, modelPlusGapLimit=-1., modelPlusFarLimit=-1.)
    carrot = NS(prepare_control_active=False, atc_active=False, lane_change_active=False, soft_hold_active=False,
                xState=NS(name='lead'), stop_distance=4.5)
    return sm, plan, carrot, self.far, now

  def warm(self):
    for i in range(11):
      args = self.data(i)
      self.gate.publish(*args)
      self.assertEqual(args[1].modelPlusGapLimit, -1. if i < 10 else -.12)

  def test_follow_inside_80_and_fresh_settings(self):
    self.warm()
    for i in range(11, 45):
      sm, plan, carrot, far, now = self.data(i)
      plan.tFollow, carrot.stop_distance = 1.32, 5.
      self.gate.publish(sm, plan, carrot, far, now)
      self.assertEqual(plan.modelPlusGapLimit, -.12)
      self.assertEqual(self.calls[-1][1:5], (4., 25., 1.32, 5.))
      self.assertLess(self.calls[-1][0], 80.)

  def test_matching_far_handoff_no_command_on_pending_frame(self):
    for i in range(11):
      sm, now = samples.inputs(i, action=.3, moving=21., start=150.)
      self.far.limit(sm, now, .4)
    _, plan, carrot, _, _ = self.data(10)
    sm['selfdriveState'].active = True
    sm['carState'].vCluRatio = 1.
    sm['modelV2'].action.shouldStop = False
    plan.hasLead = False
    carrot.xState.name = 'cruise'
    self.gate.publish(sm, plan, carrot, self.far, now)
    self.assertEqual(plan.modelPlusFarLimit, -.12)
    for i in (11, 12):
      sm, plan, carrot, far, now = self.data(i)
      sm['liveTracks'].points[0].dRel += 68.
      sm['radarState'].leadOne.dRel += 68.
      plan.fastLeadMask = int(i == 12)
      self.gate.publish(sm, plan, carrot, far, now)
      self.assertEqual(plan.modelPlusGapLimit, -.12 if i == 12 else -1.)
    self.assertEqual(len(self.calls), 2)

  def test_evidence_loss_and_faults_reset(self):
    for key in ('pedal', 'brake', 'aeb', 'fcw', 'track', 'cutin', 'bad', 'mismatch', 'stale', 'lane', 'miss',
                'state', 'repeat', 'timeout', 'invalid', 'stop', 'hold', 'clock', 'corroboration', 'second'):
      self.gate.reset()
      self.warm()
      sm, plan, carrot, far, now = self.data(11)
      point = sm['liveTracks'].points[0]
      radar = sm['radarState']
      cs = sm['carState']
      failures = {
        'pedal': (cs, 'gasPressed', True), 'brake': (cs, 'brakePressed', True),
        'aeb': (cs, 'stockAeb', True), 'fcw': (plan, 'fcw', True),
        'track': (radar.leadOne, 'radarTrackId', 33), 'cutin': (radar.leadCutInRisk, 'status', True),
        'bad': (radar, 'pv5LeadAmbiguous', True), 'mismatch': (point, 'dRel', 20.),
        'stale': (plan, 'liveTracksMonoTime', 0), 'lane': (point, 'pv5InMyLane', 0),
        'miss': (point, 'pv5MissCount', 1), 'state': (point, 'trackState', 3),
        'repeat': (point, 'pv5InMyLaneMonoTime', 1_500_000_000), 'timeout': (cs, 'canTimeout', True),
        'invalid': (plan, 'tFollow', math.nan), 'stop': (plan, 'shouldStop', True),
        'hold': (carrot, 'soft_hold_active', True), 'clock': (plan, 'fastLeadMask', 0),
        'corroboration': (radar.leadOne, 'modelProb', .39), 'second': (radar, 'leadTwo', NS(status=True, dRel=30.)),
      }
      setattr(*failures[key])
      self.gate.publish(sm, plan, carrot, far, now)
      self.assertEqual(plan.modelPlusGapLimit, -1., key)
      self.assertIsNone(self.gate.ceiling, key)

  def test_opening_stronger_model_and_invalid_numbers(self):
    self.warm()
    self.assertEqual(self.gate.step(1_550_000_000, 32, 79.8, 3., 25., 1.56, 4.5, -1.5), -.12)
    self.assertEqual(self.calls[-1][-2], -.12)
    self.assertIsNone(self.gate.step(1_600_000_000, 32, 79.7, -1., 25., 1.56, 4.5, .2))
    for d, u in [(24., 1.), (90., -.5), (math.nan, 2.)]:
      for i in range(12):
        self.assertIsNone(self.gate.step((i+1)*50_000_000, 32, d, u, 25., 1.56, 4.5, .1))
    for bad in (math.nan, -1., 10.):
      gate = GapFollower(lambda *args: bad)
      self.assertIsNone(gate.step(10, 32, 125., 4., 25., 1.56, 4.5, .1, far=True))

  def test_selector_checks_identity_and_preserves_stronger_braking(self):
    f = stops.NativePlusStopTest()
    f.setUp()
    f.cs.vEgo, f.cs.vCruise, f.cs.steeringAngleDeg = 25., 110., 0.
    f.action.shouldStop = f.cs.standstill = f.plan.shouldStop = False
    f.action.desiredAcceleration, f.action.desiredVelocity = .4, 28.
    f.lead.dRel, f.lead.vRel, f.lead.vLead = 65., -2., 23.
    f.lead.modelProb, f.lead.cutOutConfidence = .7, 0.
    f.radar.leadCutInRisk = NS(status=False)
    f.plan.fastLeadTrackId, f.plan.fastLeadMask, f.plan.modelPlusGapLimit = 42, 1, -.22
    f.step()
    f.step()
    def target():
      return f.selector.longitudinal(f.sm, f.now, False, (-3.5, 2.))[0].aTarget
    self.assertAlmostEqual(target(), -.22)
    f.selector.accel = -1.4
    self.assertEqual(target(), -1.4)
    f.selector.accel = .4
    for obj, name, bad in ((f.lead, 'radarTrackId', 43), (f.lead, 'vRel', .1), (f.plan, 'fastLeadMask', 0),
                           (f.plan, 'modelPlusGapLimit', -1.), (f.cs, 'leftBlinker', True),
                           (f.radar.leadCutInRisk, 'status', True), (f.lead, 'cutOutConfidence', .8)):
      saved = getattr(obj, name)
      setattr(obj, name, bad)
      self.assertEqual(target(), .4, name)
      setattr(obj, name, saved)
