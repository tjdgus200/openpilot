"""Synthetic mode 4 moving-primary transition contracts at 20 Hz."""
from types import SimpleNamespace as NS
import unittest

from openpilot.selfdrive.controls.tests import test_pv5_far_radar as samples
from openpilot.selfdrive.controls.tests import test_pv5_gap as gap_fixtures


class TransitionChecks(unittest.TestCase):
  def frame(self, fixture, i, *, selected_at=11, overlay_at=12, strong_at=10):
    _, plan, carrot, far, _ = fixture.data(i)
    action = .43 if i == overlay_at else .31
    sm, now = samples.inputs(i, action=action, moving=21., start=150.,
                             prob=.4 if i >= strong_at else .2)
    sm['selfdriveState'].active = True
    sm['carState'].vCluRatio = 1.
    sm['modelV2'].action.shouldStop = False
    radar = sm['radarState']
    radar.leadCutInRisk = NS(status=False)
    point = sm['liveTracks'].points[0]
    selected = i >= selected_at
    if selected:
      radar.leadOne = NS(status=True, radar=True, radarTrackId=point.trackId,
                         modelProb=.4, cutOutConfidence=0., dRel=point.dRel, vRel=point.vRel)
    plan.hasLead = selected
    plan.fastLeadMask = int(selected and i >= overlay_at)
    plan.fastLeadTrackId = point.trackId if plan.fastLeadMask else 0
    plan.liveTracksMonoTime = sm.logMonoTime['liveTracks']
    plan.longitudinalPlanSource = 'lead0' if selected else 'cruise'
    carrot.xState.name = 'lead' if selected else 'cruise'
    return sm, plan, carrot, far, now

  def run_transition(self, *, fault=None, fault_at=(10,), final=12, first=0, **options):
    fixture = gap_fixtures.GapChecks()
    fixture.setUp()
    observed = []
    for i in range(first, final + 1):
      sm, plan, carrot, far, now = self.frame(fixture, i, **options)
      if fault and i in fault_at:
        fault(sm, plan)
      far.limit(sm, now, .5)
      fixture.gate.publish(sm, plan, carrot, far, now)
      observed.append((plan.modelPlusFarLimit, plan.modelPlusGapLimit))
    return observed, fixture.calls

  def test_matching_strong_vision_bridges_selection_and_overlay(self):
    outputs, calls = self.run_transition()
    self.assertEqual(outputs[:-1], [(-1., -1.)] * 12)
    self.assertEqual(outputs[-1], (-1., -.12))
    self.assertEqual(len(calls), 1)
    self.assertEqual(calls[0][:6], (147.6, 4., 25., 1.56, 4.5, .43))

  def test_less_than_half_second_has_no_inherited_qualification(self):
    # Overlay at absolute frame 9, only 450 ms after the first observation.
    outputs, calls = self.run_transition(strong_at=7, selected_at=8, overlay_at=9, final=9)
    self.assertEqual(outputs, [(-1., -1.)] * 10)
    self.assertEqual(calls, [])

  def test_rejected_transition_cannot_use_raw_history(self):
    def conflicting_front(sm, plan):
      points = sm['liveTracks'].points
      points.append(NS(**(vars(points[0]) | {'trackId': 35, 'dRel': 55.})))

    def swap(sm, plan):
      sm['liveTracks'].points[0].trackId = 33

    def swap_primary(sm, plan):
      swap(sm, plan)
      sm['radarState'].leadOne.radarTrackId = plan.fastLeadTrackId = 33

    def unrelated_forecast(sm, plan):
      sm['modelV2'].leadsV3[0].prob = .39
      sm['modelV2'].leadsV3[1].prob = .9

    def duplicate(sm, plan):
      points = sm['liveTracks'].points
      points.insert(0, NS(**(vars(points[0]) | {'yRel': 4.})))

    faults = (
      ('only a future lead score crossed', 10, unrelated_forecast),
      ('weak primary on pending tick', 11, unrelated_forecast),
      ('weak primary on overlay', 12, unrelated_forecast),
      ('duplicate return', 12, duplicate),
      ('missing lane', 10, lambda sm, _: setattr(sm['modelV2'], 'laneLines', [])),
      ('second lead', 10, lambda sm, _: setattr(sm['radarState'].leadTwo, 'status', True)),
      ('stale radar slot', 10, lambda sm, _: setattr(sm['liveTracks'].points[0], 'pv5InMyLaneMonoTime', 1_450_000_000)),
      ('low track quality', 10, lambda sm, _: setattr(sm['liveTracks'].points[0], 'pv5Substate', 1)),
      ('lateral jump', 12, lambda sm, _: setattr(sm['liveTracks'].points[0], 'yRel', .7)),
      ('missed vision frame', 11, lambda sm, _: setattr(sm['modelV2'], 'frameId', 13)),
      ('invalid steering', 10, lambda sm, _: setattr(sm['carState'], 'steeringAngleDeg', 6.)),
      ('driver braking', 10, lambda sm, _: setattr(sm['carState'], 'brakePressed', True)),
      ('conflicting front return', 10, conflicting_front),
      ('conflicting front return on overlay', 12, conflicting_front),
      ('track swap before selection', 10, swap),
      ('primary and overlay switch identity together', 12, swap_primary),
      ('missing scan', 10, lambda sm, _: sm['liveTracks'].points.clear()),
      ('missing direct point on overlay', 12, lambda sm, _: sm['liveTracks'].points.clear()),
      ('radar fault', 11, lambda sm, _: setattr(sm['radarState'].radarErrors, 'radarFault', True)),
      ('CAN fault', 10, lambda sm, _: setattr(sm['carState'], 'canTimeout', True)),
      ('gas override', 11, lambda sm, _: setattr(sm['carState'], 'gasPressed', True)),
      ('stale scan', 11, lambda sm, _: setattr(sm['liveTracks'], 'pv5FrontScanMonoTime', 0)),
      ('repeated model frame', 10, lambda sm, _: setattr(sm['modelV2'], 'frameId', 9)),
      ('different vision range', 10, lambda sm, _: sm['modelV2'].leadsV3[0].x.__setitem__(0, 80.)),
      ('different vision speed', 10, lambda sm, _: sm['modelV2'].leadsV3[0].v.__setitem__(0, 10.)),
      ('selected radar lacks model support', 12, lambda sm, _: setattr(sm['radarState'].leadOne, 'modelProb', .39)),
      ('overlay identifies another track', 12, lambda _, plan: setattr(plan, 'fastLeadTrackId', 35)),
      ('no measured direct track', 12, lambda sm, _: setattr(sm['liveTracks'].points[0], 'measured', False)),
      ('cut-in risk', 11, lambda sm, _: setattr(sm['radarState'].leadCutInRisk, 'status', True)),
    )
    for name, frame, fault in faults:
      with self.subTest(fault=name):
        outputs, calls = self.run_transition(fault=fault, fault_at=(frame,))
        self.assertEqual(outputs, [(-1., -1.)] * 13)
        self.assertEqual(calls, [])

  def test_selected_overlay_still_qualifies_on_its_own_history(self):
    outputs, calls = self.run_transition(selected_at=0, overlay_at=0, strong_at=0, final=11)
    self.assertEqual(outputs[:10], [(-1., -1.)] * 10)
    self.assertEqual(outputs[10:], [(-1., -.12)] * 2)
    self.assertEqual([call[-2] for call in calls], [.31, -.12])

  def test_partial_transition_keeps_checking_until_both_clocks_qualify(self):
    options = dict(strong_at=5, selected_at=6, overlay_at=7, final=17)
    outputs, _ = self.run_transition(**options)
    self.assertEqual(outputs[:10], [(-1., -1.)] * 10)
    self.assertEqual(outputs[10], (-1., -.12))

    def lose_match(sm, plan):
      sm['modelV2'].leadsV3[0].prob = .39
    outputs, _ = self.run_transition(fault=lose_match, fault_at=(9,), **options)
    # No borrowed time after loss. The independently selected path starts at 7.
    self.assertEqual(outputs[:17], [(-1., -1.)] * 17)
    self.assertEqual(outputs[17], (-1., -.12))

    def slow_scan(sm, plan):
      sm['liveTracks'].points[0].pv5InMyLaneMonoTime -= 1
      sm['liveTracks'].pv5FrontScanMonoTime -= 1
    outputs, _ = self.run_transition(fault=slow_scan, fault_at=(10,), **options)
    self.assertEqual(outputs[10:12], [(-1., -1.), (-1., -.12)])

  def test_no_pending_command_and_no_second_pending_grace(self):
    outputs, calls = self.run_transition(overlay_at=13, final=13)
    self.assertEqual(outputs, [(-1., -1.)] * 14)
    self.assertEqual(calls, [])

  def test_only_the_same_moving_lead_can_borrow_time(self):
    def stationary(sm, plan):
      sm['carState'].vEgo = 25.
      sm['liveTracks'].points[0].vRel = -25.
      sm['modelV2'].leadsV3[0].v[0] = 0.
    outputs, _ = self.run_transition(fault=stationary, fault_at=(9,))
    self.assertEqual(outputs, [(-1., -1.)] * 13)

  def test_live_tracks_clock_can_switch_before_the_next_camera_frame(self):
    # Pending and first overlay share the camera frame, not the radar scan.
    def hold(sm, plan):
      md = sm['modelV2']
      md.frameId -= 1
      md.timestampEof -= 50_000_000
      sm.logMonoTime['modelV2'] -= 50_000_000
      # Reuse the original sample exactly, including its floating-point bits.
      md.leadsV3[0].x[0] = samples.inputs(md.frameId, moving=21., start=150.)[0]['modelV2'].leadsV3[0].x[0]

    def repeat_scan(sm, plan):
      hold(sm, plan)
      sm['liveTracks'].pv5FrontScanMonoTime -= 50_000_000
      sm['liveTracks'].points[0].pv5InMyLaneMonoTime -= 50_000_000

    for change, expected in ((hold, -.12), (repeat_scan, -1.)):
      outputs, _ = self.run_transition(fault=change, fault_at=(12,))
      self.assertEqual(outputs[-1][1], expected)

    # At the 500 ms radar sample only 450 ms of camera evidence have passed.
    outputs, _ = self.run_transition(strong_at=8, selected_at=9, overlay_at=10, final=11, fault=hold, fault_at=(10, 11))
    self.assertEqual(outputs[10:], [(-1., -1.), (-1., -.12)])

  def test_early_limit_reaches_pid_and_preserves_model_braking(self):
    from openpilot.selfdrive.controls.tests import test_pv5_model_brake as brake
    outputs, _ = self.run_transition()
    for model, expected in ((.4, -.12), (-1.2, -1.2)):
      controller = brake.TestPv5ModelBrake()
      controller.setUp()
      f = controller.f
      f.cs.steeringAngleDeg = 0.
      f.plan.modelPlusFarLimit, f.plan.modelPlusGapLimit = outputs[-1]
      f.plan.hasLead = f.lead.status = True
      f.plan.fastLeadMask = 1
      f.plan.fastLeadTrackId = f.lead.radarTrackId = 32
      f.lead.dRel, f.lead.vRel, f.lead.vLead = 147.6, -4., 21.
      f.lead.modelProb, f.lead.cutOutConfidence = .4, 0.
      f.radar.leadCutInRisk = NS(status=False)
      actuator = controller.step(model)
      self.assertEqual((actuator.aTarget, actuator.accel), (expected, expected))

  def test_far_reset_does_not_leave_an_admission_marker(self):
    fixture = gap_fixtures.GapChecks()
    fixture.setUp()
    for i in range(13):
      sm, plan, carrot, far, now = self.frame(fixture, i)
      far.limit(sm, now, .5)
      if i == 10:
        self.assertEqual(far.vision_handoff, sm['modelV2'].timestampEof)
        far.reset()
      fixture.gate.publish(sm, plan, carrot, far, now)
      self.assertEqual(plan.modelPlusGapLimit, -1.)
    self.assertEqual(fixture.calls, [])

  def test_pending_cannot_extend_the_120_ms_handoff(self):
    def later_scan(sm, plan):
      for topic in sm.logMonoTime:
        sm.logMonoTime[topic] += 25_000_000
      sm['liveTracks'].pv5FrontScanMonoTime += 25_000_000
      sm['liveTracks'].points[0].pv5InMyLaneMonoTime += 25_000_000
    fixture = gap_fixtures.GapChecks()
    fixture.setUp()
    for i in range(13):
      sm, plan, carrot, far, now = self.frame(fixture, i)
      if i == 12:
        later_scan(sm, plan)
        now += 25_000_000
      far.limit(sm, now, .5)
      fixture.gate.publish(sm, plan, carrot, far, now)
    self.assertEqual(plan.modelPlusGapLimit, -1.)
    self.assertEqual(fixture.calls, [])

  def test_confirmed_far_ceiling_does_not_cross_a_missing_scan(self):
    def missed(sm, plan):
      sm['liveTracks'].points[0].pv5MissCount = 1
    outputs, calls = self.run_transition(strong_at=11, selected_at=11, overlay_at=12,
                                         fault=missed, fault_at=(11,))
    self.assertEqual(outputs[10], (-.12, -1.))
    self.assertEqual(outputs[11:], [(-1., -1.), (-1., -1.)])
    self.assertEqual(len(calls), 1)
