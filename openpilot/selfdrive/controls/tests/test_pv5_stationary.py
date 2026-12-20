"""PC only. Exercise evidence admission and the Mode 4 handoff with synthetic observations."""
from types import SimpleNamespace as NS
import math
import unittest

from openpilot.selfdrive.controls.lib.pv5_stationary import StationaryLead, stationary_request
from openpilot.selfdrive.controls.lib.longitudinal_mode import ModelLongitudinal
from openpilot.selfdrive.controls.tests import test_native_plus_stop as stops
from openpilot.selfdrive.controls.tests import test_pv5_far_radar as far


class StationaryLeadTest(unittest.TestCase):
  def setUp(self):
    self.gate = StationaryLead()

  def frame(self, i, *, kph=110., start=160., accel=-3.):
    speed = kph / 3.6
    msg, now = far.inputs(i, prob=.95, action=0., start=start + (25.-speed) * .05*i, coverage=192.)
    sm = stops.Messages(msg)
    sm.logMonoTime, sm.valid, sm.alive = msg.logMonoTime, msg.valid, msg.alive
    sm['selfdriveState'].active = True
    sm['carState'].vEgo = speed
    sm['carState'].vCruise = kph
    sm['carState'].vCluRatio = 1.
    md = sm['modelV2']
    md.action.shouldStop = False
    md.action.desiredVelocity = speed
    md._has = lambda k: k == 'action'
    q = sm['liveTracks'].points[0]
    q.vRel, q.pv5InMyLane = -speed, 2
    r = sm['radarState']
    r.leadOne = NS(status=True, radar=True, radarTrackId=32, modelProb=.95, dRel=q.dRel,
                   yRel=0., vRel=-speed, vLead=0., cutOutConfidence=0.)
    r.leadLeft, r.leadRight, r.leadCutInRisk = NS(status=False), NS(status=False), NS(status=False)
    r.leadsLeft, r.leadsRight, r.leadsLeft2, r.leadsRight2, r.leadsCutIn = [], [], [], [], []
    stamp = sm.logMonoTime
    plan = NS(modelPlusReady=True, modelPlusFarLimit=-1., modelPlusGapLimit=-1., longitudinalControlMode=4,
              modelMonoTime=stamp['modelV2'], deprecated=NS(radarStateMonoTime=stamp['radarState']),
              liveTracksMonoTime=stamp['liveTracks'], fastLeadTrackId=32, fastLeadMask=1, hasLead=True,
              aTarget=accel, vTargetNow=speed, jTargetNow=0., longitudinalPlanSource='lead0',
              shouldStop=False, signalAssistAction=0, allowThrottle=True, allowBrake=True, fcw=False)
    sm['longitudinalPlan'] = plan
    sm['driverMonitoringState'] = NS()
    sm.seen = {}
    for key in ('driverMonitoringState', 'longitudinalPlan'):
      sm.valid[key] = sm.alive[key] = True
      stamp[key] = now
    carrot = NS(prepare_control_active=False, atc_active=False, lane_change_active=False, soft_hold_active=False)
    return sm, plan, carrot, now

  def publish(self, args):
    self.gate.publish(*args)
    return args[1].modelPlusStationaryDistance

  def test_highway_model_holds_speed_and_mpc_brakes_before_stop_flag(self):
    old, new = (ModelLongitudinal(145, plus=True) for _ in range(2))
    new.plus.pv5_stationary = True
    for i in range(8):
      sm, plan, carrot, now = self.frame(i)
      distance = self.publish((sm, plan, carrot, now))
      self.assertEqual(distance > 0., i >= 2)
      if i >= 2:
        self.assertAlmostEqual(distance, 160.-i*110./3.6*.05)
      for selector in (old, new):
        selector.observe(sm, now)
      if i:
        a, b = [sel.longitudinal(sm, now, False, (-4., 2.5)) for sel in (old, new)]
        self.assertTrue(a[2] and b[2])
        self.assertEqual(a[0].aTarget, 0.)
        self.assertEqual(b[0].aTarget, -3. if i >= 2 else 0.)
        self.assertEqual(b[1][1], b[0].aTarget)
        self.assertFalse(b[0].shouldStop)
        self.assertFalse(new.resume_allowed)

  def test_only_negative_mpc_request_is_forwarded(self):
    for i, accel in enumerate((0., .3, .2, -1., 0., -4., -4.01, math.nan, math.inf)):
      active = self.publish(self.frame(i, accel=accel)) > 0.
      self.assertEqual(active, i in (3, 5))

  def test_acquires_new_lead_at_or_above_18_kph(self):
    for kph in (17.99, 18., 18.01, 30.):
      with self.subTest(kph=kph):
        self.gate.reset()
        for i in range(4):
          self.assertEqual(self.publish(self.frame(i, kph=kph)) > 0., kph >= 18. and i >= 2)

  def test_approach_continues_at_18_kph_and_reacquires_after_speed_drop(self):
    for i in range(3):
      self.publish(self.frame(i, kph=18.01))
    self.assertGreater(self.publish(self.frame(3, kph=18.)), 0.)
    self.assertEqual(self.publish(self.frame(4, kph=17.99)), 0.)
    self.assertEqual(self.publish(self.frame(5, kph=18.)), 0.)
    self.assertEqual(self.publish(self.frame(6, kph=18.)), 0.)
    self.assertGreater(self.publish(self.frame(7, kph=18.)), 0.)

  def test_control_tick_rechecks_18_kph_with_qualified_plan(self):
    for i in range(3):
      sm, plan, carrot, now = self.frame(i, kph=18.)
      self.publish((sm, plan, carrot, now))
    self.assertTrue(stationary_request(sm, plan, now))
    sm['carState'].vEgo = 17.99 / 3.6
    self.assertFalse(stationary_request(sm, plan, now))

  def test_stationary_and_queue_use_same_brake_at_18_kph(self):
    queue_only, both = (ModelLongitudinal(145, plus=True) for _ in range(2))
    both.plus.pv5_stationary = True
    for i in range(3):
      sm, plan, carrot, now = self.frame(i, kph=18., start=10.)
      self.publish((sm, plan, carrot, now))
      for selector in (queue_only, both):
        selector.observe(sm, now)
    self.assertTrue(stationary_request(sm, plan, now))
    self.assertLessEqual(sm['radarState'].leadOne.dRel, 12.)
    queue_result, both_result = (selector.longitudinal(sm, now, False, (-4., 2.5))
                                 for selector in (queue_only, both))
    self.assertTrue(queue_result[2] and both_result[2])
    self.assertEqual(queue_result[0].aTarget, -3.)
    self.assertEqual(both_result[0].aTarget, queue_result[0].aTarget)
    self.assertEqual(both_result[1], queue_result[1])

  def test_each_loss_erases_history_and_does_not_retain_a_brake(self):
    for key in ('planmode', 'invalid_target', 'driver', 'gas', 'fcw', 'stock', 'hold', 'force', 'mode', 'solver', 'stale', 'gear',
                'lane', 'lateral', 'path', 'coverage', 'vision', 'moving', 'side', 'cutin', 'closer',
                'off', 'source', 'missing', 'estimate', 'partial', 'duplicate', 'ghost', 'scan', 'other',
                'speed', 'slot', 'gap', 'repeat', 'frame', 'blink', 'invalid', 'modelstop', 'stop', 'fault'):
      with self.subTest(failure=key):
        self.gate.reset()
        for i in range(3):
          self.publish(self.frame(i))
        sm, p, c, now = self.frame(3)
        cs, tr, r, md = sm['carState'], sm['liveTracks'], sm['radarState'], sm['modelV2']
        q = tr.points[0]
        if key == 'stale':
          now += 170_000_000
        elif key == 'slot':
          q.trackId = p.fastLeadTrackId = r.leadOne.radarTrackId = 33
        elif key == 'gap':
          q.dRel += 2.
          r.leadOne.dRel = q.dRel
        else:
          obj, name, val = {
            'planmode': (p,'longitudinalControlMode',3), 'invalid_target': (p,'aTarget',math.nan),
            'driver': (cs,'brakePressed',True), 'gas': (cs,'gasPressed',True), 'fcw': (p,'fcw',True),
            'stock': (cs,'stockAeb',True), 'hold': (cs,'softHoldActive',1), 'force': (sm['controlsState'],'forceDecel',True),
            'mode': (sm['selfdriveState'],'experimentalMode',True), 'solver': (p,'modelPlusReady',False),
            'gear': (cs,'gearShifter','reverse'), 'lane': (q,'pv5InMyLane',1), 'lateral': (q,'yRel',2.),
            'path': (md,'laneLineProbs',[0., .1, .98, 0.]), 'coverage': (md.position,'x',[0., 10., 30., 80.]),
            'vision': (md.leadsV3[0],'prob',.35), 'moving': (md.leadsV3[0],'v',[23.]),
            'side': (r,'leadsLeft',[r.leadOne]), 'cutin': (r.leadCutInRisk,'status',True),
            'closer': (r,'leadTwo',NS(status=True,dRel=80.)), 'off': (sm['carControl'],'longActive',False),
            'source': (p,'longitudinalPlanSource','lead1'), 'missing': (tr,'points',[]), 'estimate': (q,'trackState',3),
            'partial': (q,'pv5MissCount',1), 'duplicate': (tr,'points',[q,q]), 'ghost': (q,'measured',False),
            'scan': (tr,'pv5FrontScanMonoTime',0), 'other': (q,'radarSource','scc'), 'speed': (q,'vRel',math.nan),
            'repeat': (md,'timestampEof',md.timestampEof-50_000_000), 'frame': (md,'frameId',0),
            'blink': (cs,'leftBlinker',True), 'invalid': (q,'yvRel',math.nan), 'modelstop': (md.action,'shouldStop',True),
            'stop': (p,'shouldStop',True), 'fault': (tr.errors,'radarFault',True),
          }[key]
          setattr(obj, name, val)
        self.assertEqual(self.publish((sm,p,c,now)), 0.)
        self.assertEqual(self.publish(self.frame(4)), 0.)

  def test_never_qualify_on_duplicate_or_stale_input(self):
    for mode in ('repeat', 'invalid', 'stale'):
      self.gate.reset()
      for i in range(8):
        args = self.frame(i)
        if mode == 'invalid':
          args[0].valid['liveTracks'] = False
        elif mode == 'stale':
          args[0].logMonoTime['modelV2'] -= 300_000_000
        elif mode == 'repeat':
          args = self.frame(0)
        self.assertEqual(self.publish(args), 0.)

  def test_control_tick_rechecks_current_vision_and_track(self):
    for key in ('lanechange','track','closer','age','side','vision','speed','stale','ambiguous','range'):
      with self.subTest(failure=key):
        self.gate.reset()
        for i in range(3):
          sm, p, c, now = self.frame(i)
          self.publish((sm,p,c,now))
        self.assertTrue(stationary_request(sm,p,now))
        r, md = sm['radarState'], sm['modelV2']
        obj,name,val = {
          'lanechange':(md.meta,'laneChangeState','laneChangeStarting'), 'track':(r.leadOne,'radarTrackId',33),
          'closer':(r,'leadTwo',NS(status=True,dRel=80.)), 'age':(p,'liveTracksMonoTime',0),
          'side':(r,'leadsRight2',[r.leadOne]), 'vision':(md.leadsV3[0],'x',[30.]),
          'speed':(md.leadsV3[0],'v',[24.]), 'stale':(r,'mdMonoTime',0),
          'ambiguous':(r,'pv5LeadAmbiguous',True), 'range':(p,'modelPlusStationaryDistance',55.)
        }[key]
        setattr(obj,name,val)
        self.assertFalse(stationary_request(sm,p,now))
