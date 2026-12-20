"""PC contracts for distance-dependent moving targets in PV5 mode 4."""
import math
from types import SimpleNamespace as NS
import unittest

from openpilot.selfdrive.controls.lib.pv5_far_radar import FarRadarApproach, moving_vision_min
from openpilot.selfdrive.controls.tests import test_pv5_far_radar as samples
from openpilot.selfdrive.controls.tests import test_pv5_gap as fixtures
from openpilot.selfdrive.controls.tests import test_pv5_model_brake as brake


class DistanceChecks(unittest.TestCase):
  def trace(self, end, prob, *, selected=None, pending=False, score=0., frames=11, fault=None, delay=0.):
    fixture = fixtures.GapChecks()
    fixture.setUp()
    fixture.far.delay = delay
    out = []
    for i in range(frames):
      _, plan, carrot, far, _ = fixture.data(i)
      sm, now = samples.inputs(i, action=.3, moving=21., start=end+2., prob=prob, coverage=192.)
      sm['selfdriveState'].active = True
      sm['carState'].vCluRatio = 1.
      sm['modelV2'].action.shouldStop = False
      sm.logMonoTime['liveTracks'] = sm['modelV2'].timestampEof
      radar = sm['radarState']
      radar.leadCutInRisk = NS(status=False)
      point = sm['liveTracks'].points[0]
      chosen = selected is not None and i >= selected
      if chosen:
        radar.leadOne = NS(status=True, radar=True, radarTrackId=32, modelProb=score, cutOutConfidence=0.,
                           dRel=point.dRel, vRel=point.vRel, yRel=0., vLead=21.)
      plan.hasLead = chosen
      plan.fastLeadMask = int(chosen and (not pending or i > selected))
      plan.fastLeadTrackId = 32 if plan.fastLeadMask else -1
      plan.liveTracksMonoTime = sm.logMonoTime['liveTracks']
      plan.longitudinalPlanSource = 'lead0' if chosen else 'cruise'
      carrot.xState.name = 'lead' if chosen else 'cruise'
      if fault:
        fault(sm, plan, i)
      far.limit(sm, now, .5)
      fixture.gate.publish(sm, plan, carrot, far, now)
      self.last_distance = getattr(plan, 'modelPlusGapVisionDistance', 0.)
      if not chosen or plan.modelPlusGapLimit == -1.:
        self.assertEqual(self.last_distance, 0.)
      out.append((plan.modelPlusFarLimit, plan.modelPlusGapLimit))
    return out

  def test_distance_thresholds_and_clamps(self):
    for d, minimum in [(79., .4), (80., .4), (90., .3), (100., .2), (110., .175),
                       (120., .15), (140., .1), (180., .1), (math.nan, .4), (math.inf, .4)]:
      self.assertEqual(moving_vision_min(d), minimum)
    limits = [moving_vision_min(d*.1) for d in range(800, 1921)]
    self.assertTrue(all(.10 <= b <= a <= .40 for a, b in zip(limits, limits[1:])))

  def test_exact_boundary_and_one_float_below(self):
    for d, p in ((100., .20), (120., .15), (140., .10), (160., .10)):
      for selected in (None, 0):
        accepted = (-.12, -1.) if selected is None else (-1., -.12)
        self.assertEqual(self.trace(d, p, selected=selected), [(-1., -1.)]*10 + [accepted])
        self.assertEqual(self.trace(d, math.nextafter(p, 0.), selected=selected), [(-1., -1.)]*11)

  def test_fresh_100m_acquisition_requires_qualified_moving_match(self):
    for start, moving, p, quality, want in [(100., 21., .20, 2, True), (100., 21., .19, 2, False),
                                           (99.99, 21., .30, 2, False), (100., 0., .25, 2, False),
                                           (100., 21., .2, 1, False), (100., 21., .09, 2, False)]:
      sm, now = samples.inputs(0, prob=p, start=start, moving=moving, corner=True)
      sm.logMonoTime['liveTracks'] = sm['modelV2'].timestampEof
      sm['liveTracks'].points[0].trackState = quality
      far = FarRadarApproach(0., plus=True)
      far.limit(sm, now, .4)
      self.assertEqual(far.previous is not None, want)

  def test_unchanged_stationary_and_mode_one_preview(self):
    for plus in (True, False):
      for start in (100., 125.):
        sm, now = samples.inputs(0, prob=.10, start=start, moving=0.)
        far = FarRadarApproach(0., plus=plus)
        far.limit(sm, now, .4)
        self.assertEqual(far.previous is not None, start == 125.)

  def test_selected_reported_score_does_not_replace_camera(self):
    self.assertEqual(self.trace(100., .2, selected=0, score=.2)[-1], (-1., -.12))
    for score, p in [(0., .19), (.19, .2), (math.nan, .2), (-.1, .2), (0., math.nan), (0., .01)]:
      self.assertEqual(self.trace(100., p, selected=0, score=score), [(-1., -1.)]*11)

  def test_distance_tightens_during_approach_without_grace(self):
    for selected in (0, None):
      out = self.trace(100., .2, selected=selected, frames=12)
      self.assertIn(-.12, out[10])
      self.assertEqual(out[11], (-1., -1.))

  def test_shorter_range_needs_more_confidence_and_existing_selection(self):
    self.assertEqual(self.trace(90., .30, selected=0)[-1], (-1., -.12))
    self.assertEqual(self.trace(90., .29, selected=0)[-1], (-1., -1.))
    self.assertEqual(self.trace(90., .30)[-1], (-1., -1.))
    self.assertEqual(self.trace(79., .39, selected=0)[-1], (-1., -1.))

  def test_weak_transition_keeps_evidence_without_pending_command(self):
    out = self.trace(100., .23, selected=10, pending=True, frames=13)
    self.assertEqual(out[:11], [(-1., -1.)]*11)
    self.assertEqual(out[11:], [(-1., -.12)]*2)
    self.assertEqual(self.trace(100., .23, selected=6, pending=True)[-1], (-1., -.12))

  def test_weak_transition_may_not_borrow_time_after_a_bad_overlay(self):
    def mismatch(sm, plan, i):
      if i == 7:
        plan.fastLeadTrackId = 33
    self.assertEqual(self.trace(100., .23, selected=6, pending=True, fault=mismatch), [(-1., -1.)]*11)

  def test_neither_clock_can_count_a_half_second_alone(self):
    def late_scan(sm, plan, i):
      if i == 10:
        sm['liveTracks'].pv5FrontScanMonoTime -= 1
        sm['liveTracks'].points[0].pv5InMyLaneMonoTime -= 1
    def late_camera(sm, plan, i):
      if i == 10:
        sm['modelV2'].timestampEof -= 1
    for selected in (0, None):
      for fault in (late_scan, late_camera):
        self.assertEqual(self.trace(100., .25, selected=selected, fault=fault)[-1], (-1., -1.))

  def test_conflicts_break_weak_history_before_and_after_qualification(self):
    def duplicate(sm, plan):
      p = sm['liveTracks'].points[0]
      sm['liveTracks'].points.append(NS(**(vars(p) | {'yRel': 4.})))
    def nearer(sm, plan):
      p = sm['liveTracks'].points[0]
      sm['liveTracks'].points.append(NS(**(vars(p) | {'trackId': 33, 'dRel': 50.})))
    changes = [duplicate, nearer, lambda s, _: setattr(s['modelV2'].leadsV3[1], 'prob', .9),
               lambda s, _: s['modelV2'].leadsV3[0].x.__setitem__(0, 130.),
               lambda s, _: s['modelV2'].leadsV3[0].y.__setitem__(0, 2.),
               lambda s, _: s['modelV2'].leadsV3[0].v.__setitem__(0, 15.),
               lambda s, _: setattr(s['modelV2'], 'laneLines', []),
               lambda s, _: setattr(s['liveTracks'].points[0], 'pv5MissCount', 1),
               lambda s, _: setattr(s['radarState'].leadCutInRisk, 'status', True),
               lambda s, _: setattr(s['carState'], 'gasPressed', True),
               lambda s, _: setattr(s['liveTracks'].points[0], 'measured', False)]
    for selected in (None, 0):
      for index, change in enumerate(changes):
        for at in (6, 11):
          def fault(sm, plan, i):
            if i == at:
              change(sm, plan)
          out = self.trace(100., .25, selected=selected, fault=fault, frames=13)
          self.assertEqual(out[at:], [(-1., -1.)]*(13-at), (selected, index, at))

  def test_weak_limit_reaches_control_only_on_matching_samples(self):
    for request, expected in ((.4, -.12), (-1.2, -1.2)):
      controller = brake.TestPv5ModelBrake()
      controller.setUp()
      f = controller.f
      f.cs.steeringAngleDeg = 0.
      f.plan.modelPlusFarLimit, f.plan.modelPlusGapLimit = self.trace(100., .20, selected=0)[-1]
      self.assertEqual(self.last_distance, 100.)
      f.plan.modelPlusGapVisionDistance = self.last_distance
      f.plan.hasLead = f.lead.status = True
      f.plan.fastLeadMask = 1
      f.plan.fastLeadTrackId = f.lead.radarTrackId = 32
      f.lead.dRel, f.lead.yRel, f.lead.vRel, f.lead.vLead = 100., 0., -4., 21.
      f.lead.modelProb, f.lead.cutOutConfidence = 0., 0.
      f.radar.leadCutInRisk = NS(status=False)
      f.model.leadsV3 = samples.inputs(0, start=100., prob=.2, moving=21.)[0]['modelV2'].leadsV3
      output = controller.step(request)
      self.assertEqual((output.aTarget, output.accel), (expected, expected))
      if request > 0:
        for obj, field, bad in ((f.plan, 'modelMonoTime', f.now-1),
                                (f.plan.deprecated, 'radarStateMonoTime', f.now-1),
                                (f.model.leadsV3[0], 'prob', .19), (f.lead, 'yRel', 3.),
                                (f.lead, 'vLead', 0.), (f.lead, 'modelProb', .1),
                                (f.plan, 'fastLeadTrackId', 33), (f.plan, 'modelPlusGapVisionDistance', 0.),
                                (f.plan, 'modelPlusGapVisionDistance', math.nan),
                                (f.plan, 'modelPlusGapVisionDistance', 90.)):
          saved = getattr(obj, field)
          setattr(obj, field, bad)
          self.assertEqual(f.selector.longitudinal(f.sm, f.now, False, (-3.5, 2.))[0].aTarget, request, field)
          setattr(obj, field, saved)

  def test_overlay_range_and_older_radar_state_straddle_threshold(self):
    # 100.2 m raw, 50 ms front delay, closing at 4 m/s. The full radard
    # message is a separate observation from the one in the fast plan.
    def offset(sm, plan, i):
      sm['radarState'].leadOne.dRel -= .2
      sm.logMonoTime['radarState'] -= 10_000_000
    self.assertEqual(self.trace(100.2, .20, selected=0, delay=.05, fault=offset)[-1], (-1., -.12))
    self.assertAlmostEqual(self.last_distance, 100.)
    controller = brake.TestPv5ModelBrake()
    controller.setUp()
    f = controller.f
    f.cs.steeringAngleDeg = 0.
    f.plan.modelPlusFarLimit, f.plan.modelPlusGapLimit = -1., -.12
    f.plan.modelPlusGapVisionDistance = self.last_distance
    f.plan.hasLead = f.lead.status = True
    f.plan.fastLeadMask = 1
    f.plan.fastLeadTrackId = f.lead.radarTrackId = 32
    f.lead.dRel, f.lead.yRel, f.lead.vRel, f.lead.vLead = 99.9, 0., -4., 21.
    f.lead.modelProb, f.lead.cutOutConfidence = 0., 0.
    f.radar.leadCutInRisk = NS(status=False)
    f.model.leadsV3 = samples.inputs(0, start=100., prob=.20, moving=21.)[0]['modelV2'].leadsV3
    self.assertEqual(controller.step(.4).aTarget, -.12)
    # A newer high score cannot relabel an old weak plan as a strong one.
    f.lead.modelProb = .8
    f.plan.deprecated.radarStateMonoTime -= 1
    self.assertEqual(f.selector.longitudinal(f.sm, f.now, False, (-3.5, 2.))[0].aTarget, .4)
    # A strong plan with no additional proof retains its old admission.
    f.plan.modelPlusGapVisionDistance = 0.
    self.assertEqual(f.selector.longitudinal(f.sm, f.now, False, (-3.5, 2.))[0].aTarget, -.12)

  def test_pending_time_and_continuity_do_not_survive_missing_scans(self):
    def skip(sm, plan, i):
      if i == 10:
        sm['liveTracks'].points[0].pv5MissCount = 1
    out = self.trace(100., .28, selected=10, pending=True, frames=14, fault=skip)
    self.assertEqual(out, [(-1., -1.)]*14)
    self.assertEqual(self.trace(100., .28, selected=0, frames=14, fault=skip)[10:], [(-1., -1.)]*4)

  def test_crossing_threshold_does_not_borrow_subthreshold_time(self):
    def change(sm, plan, i):
      if i <= 4:
        sm['modelV2'].leadsV3[0].prob = .17
    out = self.trace(100., .26, selected=0, frames=16, fault=change)
    self.assertEqual(out, [(-1., -1.)]*15 + [(-1., -.12)])

  def test_new_acquisition_cannot_seed_a_stationary_or_blind_return(self):
    for speed, prob in ((1.4, .25), (2., .01)):
      far = FarRadarApproach(0., plus=True)
      for i in range(2):
        sm, now = samples.inputs(i, start=110., prob=prob if i else .25, moving=speed if i else 2., corner=True)
        far.limit(sm, now, .4)
        self.assertEqual(far.previous is not None, i == 0)

  def test_initial_sample_is_tracking_only(self):
    for d, prob in ((100., .2), (140., .1)):
      # Closing at 4 m/s crosses the equality point on the second image.
      self.assertEqual(self.trace(d-2., prob), [(-1., -1.)]*11)
