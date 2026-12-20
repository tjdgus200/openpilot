from types import SimpleNamespace

import pytest

from openpilot.selfdrive.ui.onroad.pv5_hud_road import RadarLeadHistory, _scene_input
from openpilot.selfdrive.ui.tests.test_pv5_summary_road import RoadMessages


NOW_NS = 10_000_000_000


def set_stamp(sm, name, stamp):
  sm.logMonoTime[name] = stamp
  sm.recv_time[name] = stamp * 1e-9


def set_lead(lead, track_id, distance=24.):
  lead.status, lead.radar, lead.radarTrackId = True, track_id is not None, track_id if track_id is not None else -1
  lead.dRel, lead.yRel, lead.vRel = distance, 1.8, -.5


@pytest.fixture
def ui():
  sm = RoadMessages()
  sm['carState'].canValid = True
  radar = sm['radarState']
  radar.mdMonoTime = NOW_NS - 10_000_000
  set_lead(radar.leadOne, 40)
  set_lead(radar.leadTwo, 41, 32.)
  sm['carControl'].longActive = True
  plan = sm['longitudinalPlan']
  plan.modelMonoTime = radar.mdMonoTime
  plan.deprecated.radarStateMonoTime = NOW_NS
  plan.longitudinalPlanSource = 'lead0'
  return SimpleNamespace(sm=sm, started_frame=8, is_metric=True)


@pytest.mark.parametrize(('source', 'label'), [('lead0', 'L1'), ('lead1', 'L2'), ('cruise', None),
                                               ('lead2', None), ('e2e', None)])
def test_hud_tracks_actual_active_plan_slot(ui, source, label):
  ui.sm['longitudinalPlan'].longitudinalPlanSource = source
  assert _scene_input(ui, 10.)[2] == label
  ui.sm['carControl'].longActive = False
  state, _, follow = _scene_input(ui, 10.)
  assert follow is None and [vehicle.label for vehicle in state.detected_vehicles] == ['L1', 'L2']


@pytest.mark.parametrize('failure', ['control_stale', 'control_old_plan', 'plan_stale', 'radar_stale', 'future_radar',
                                     'radar_invalid', 'radar_fault', 'model_order', 'old_epoch', 'missing_lead', 'car_invalid'])
def test_hud_suppresses_incoherent_follow_marker(ui, failure):
  sm = ui.sm
  if failure == 'control_stale':
    set_stamp(sm, 'carControl', NOW_NS - 151_000_000)
  elif failure == 'control_old_plan':
    set_stamp(sm, 'carControl', NOW_NS - 10_000_000)
  elif failure == 'plan_stale':
    set_stamp(sm, 'longitudinalPlan', NOW_NS - 201_000_000)
  elif failure == 'radar_stale':
    set_stamp(sm, 'radarState', NOW_NS - 201_000_000)
    sm['radarState'].mdMonoTime = NOW_NS - 210_000_000
    sm['longitudinalPlan'].deprecated.radarStateMonoTime = sm.logMonoTime['radarState']
  elif failure == 'future_radar':
    set_stamp(sm, 'radarState', NOW_NS + 10_000_000)
  elif failure == 'radar_invalid':
    sm.valid['radarState'] = False
  elif failure == 'radar_fault':
    sm['radarState'].radarErrors.radarFault = True
  elif failure == 'model_order':
    sm['longitudinalPlan'].modelMonoTime = sm['radarState'].mdMonoTime - 1
  elif failure == 'old_epoch':
    ui.started_frame = sm.recv_frame['carControl'] + 1
  elif failure == 'missing_lead':
    sm['radarState'].leadOne.status = False
  elif failure == 'car_invalid':
    sm['carState'].canValid = False
  assert _scene_input(ui, 10.)[2] is None


def test_hud_follows_vision_only_from_exact_radar_packet(ui):
  sm = ui.sm
  set_lead(sm['radarState'].leadOne, None)
  history = RadarLeadHistory()
  history.record(ui, 10.)
  assert _scene_input(ui, 10., history)[2] == 'L1'
  set_stamp(sm, 'radarState', NOW_NS + 33_000_000)
  history.record(ui, 10.034)
  assert _scene_input(ui, 10.034, history)[2] is None


def test_hud_history_joins_lagged_plan_by_same_radar_identity_and_resets(ui):
  sm = ui.sm
  radar = sm['radarState']
  history = RadarLeadHistory()
  history.record(ui, 10.)
  set_stamp(sm, 'radarState', NOW_NS + 40_000_000)
  set_lead(radar.leadOne, 42)
  set_lead(radar.leadTwo, 40)
  history.record(ui, 10.041)
  assert _scene_input(ui, 10.041)[2] is None
  assert _scene_input(ui, 10.041, history)[2] == 'L2'

  set_stamp(sm, 'radarState', NOW_NS + 80_000_000)
  radar.leadTwo.status = False
  history.record(ui, 10.081)
  set_stamp(sm, 'radarState', NOW_NS + 100_000_000)
  set_lead(radar.leadTwo, 40)
  history.record(ui, 10.101)
  assert _scene_input(ui, 10.101, history)[2] is None

  sm['longitudinalPlan'].deprecated.radarStateMonoTime = NOW_NS + 100_000_000
  sm['longitudinalPlan'].longitudinalPlanSource = 'lead1'
  set_stamp(sm, 'longitudinalPlan', NOW_NS + 110_000_000)
  set_stamp(sm, 'carControl', NOW_NS + 120_000_000)
  set_stamp(sm, 'radarState', NOW_NS + 130_000_000)
  history.record(ui, 10.131)
  assert _scene_input(ui, 10.131, history)[2] == 'L2'
  ui.started_frame += 1
  history.record(ui, 10.131)
  assert _scene_input(ui, 10.131, history)[2] is None


def test_hud_fast_overlay_and_duplicate_track_preserve_actual_slot(ui):
  sm = ui.sm
  set_lead(sm['radarState'].leadTwo, 40)
  plan = sm['longitudinalPlan']
  plan.fastLeadMask = 3
  plan.fastLeadTrackId = 39
  plan.liveTracksMonoTime = NOW_NS
  assert _scene_input(ui, 10.)[2] is None

  plan.longitudinalPlanSource = 'lead1'
  state, _, follow = _scene_input(ui, 10.)
  assert follow == 'L2'
  assert [(v.label, v.front_track_id) for v in state.detected_vehicles] == [('L2', 40)]


def set_cut_in_sources(ui, *, measured=True, stamp=NOW_NS - 20_000_000):
  sm = ui.sm
  radar = sm['radarState']
  set_lead(radar.init('leadsCutIn', 1)[0], 40)
  set_lead(radar.leadCutInRisk, 40)
  radar.pv5CutInCandidates = [dict(radarTrackId=42, sourceMonoTime=stamp, dRel=24., yRel=1.8, vRel=-.5)]
  sm['liveTracks'].points = [dict(trackId=track_id, measured=measured, dRel=24., yRel=1.8, vRel=-.5,
                                 pv5InMyLane=2, pv5InMyLaneMonoTime=stamp)
                             for track_id in (40, 42, 43)]


def test_hud_cut_in_marks_same_identity_and_keeps_other_objects_unmarked(ui):
  set_cut_in_sources(ui)
  state, _, follow = _scene_input(ui, 10.)
  assert follow == 'L1'
  assert [(v.label, v.radar_track_id, v.cut_in) for v in state.detected_vehicles] == [
    ('L1', 40, True), ('L2', 41, False), ('T42', 42, True),
  ]
  assert [p.front_track_id for p in state.radar_points] == [43]


@pytest.mark.parametrize(('delta_ns', 'lane', 'shown'), [(10_000_000, 2, True), (-1, 2, False),
                                                         (21_000_000, 2, False), (10_000_000, 1, False)])
def test_hud_cutin_accepts_newer_raw_same_slot_only_if_still_current(ui, delta_ns, lane, shown):
  set_cut_in_sources(ui)
  point = ui.sm['liveTracks'].points[1]
  point.pv5InMyLane, point.pv5InMyLaneMonoTime = lane, point.pv5InMyLaneMonoTime + delta_ns
  state, _, _ = _scene_input(ui, 10.)
  assert any(v.radar_track_id == 42 and v.cut_in for v in state.detected_vehicles) == shown


@pytest.mark.parametrize(('failure', 'detected'), [('old_source', True), ('future_source', True),
                                                  ('no_measurement', False), ('error', False), ('expired', False),
                                                  ('non_finite', False), ('dropped_id', False), ('duplicate_id', False)])
def test_hud_cut_in_clears_without_current_measured_evidence(ui, failure, detected):
  sm = ui.sm
  set_cut_in_sources(ui, measured=failure != 'no_measurement',
                     stamp=NOW_NS + {'old_source': -151_000_000, 'future_source': 1}.get(failure, -20_000_000))
  if failure == 'error':
    sm['liveTracks'].errors.canError = True
  elif failure == 'expired':
    set_stamp(sm, 'liveTracks', NOW_NS - 151_000_000)
  elif failure == 'non_finite':
    for point in sm['liveTracks'].points:
      point.vRel = float('nan')
  elif failure == 'dropped_id':
    sm['liveTracks'].points = [dict(trackId=43, measured=True, dRel=24., yRel=1.8, vRel=-.5)]
  elif failure == 'duplicate_id':
    sm['liveTracks'].points = [dict(trackId=track_id, measured=True, dRel=24., yRel=1.8, vRel=-.5,
                                   pv5InMyLane=2, pv5InMyLaneMonoTime=NOW_NS - 20_000_000)
                               for track_id in (40, 40, 42, 42)]
  state, _, _ = _scene_input(ui, 10.)
  assert [v.radar_track_id for v in state.detected_vehicles if v.cut_in] == ([40] if detected else [])


@pytest.mark.parametrize('side', ['left', 'right'])
def test_early_bsd_sets_only_same_side_road_warning_and_expires(ui, side):
  from openpilot.selfdrive.ui.onroad.pv5_hud_road import _early_bsd_sides

  ui.CP = SimpleNamespace(carFingerprint='KIA_PV5', notCar=False)
  cs = ui.sm['carState']
  early_field = f'pv5HudBsd{side.capitalize()}Until'
  original_field = 'rightBlindspot' if side == 'left' else 'leftBlindspot'
  setattr(cs, early_field, NOW_NS + 50_000_000)
  setattr(cs, original_field, True)
  attach = lambda now: _scene_input(ui, now, early=_early_bsd_sides(ui, now))[0]
  assert _early_bsd_sides(ui, 10.01) == (side == 'left', side == 'right')
  assert attach(10.01).left_blindspot and attach(10.01).right_blindspot
  state = attach(10.05)
  assert (state.left_blindspot, state.right_blindspot) == (side != 'left', side != 'right')
  assert not getattr(cs, 'leftBlindspot' if side == 'left' else 'rightBlindspot')

  ui.CP.notCar = True
  assert _early_bsd_sides(ui, 10.01) == (False, False)
  ui.CP.notCar = False
  ui.sm.valid['carState'] = False
  assert _early_bsd_sides(ui, 10.01) == (False, False)
