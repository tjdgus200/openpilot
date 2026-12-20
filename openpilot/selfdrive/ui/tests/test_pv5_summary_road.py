from types import SimpleNamespace

import pyray as rl
import pytest

from openpilot.cereal import log
from openpilot.selfdrive.ui.onroad import pv5_hud_road as hud
from openpilot.selfdrive.ui.onroad import pv5_summary_road as road


class RoadMessages(dict):
  def __init__(self):
    super().__init__((name, log.Event.new_message().init(name)) for name in
                     ('carState', 'modelV2', 'liveTracks', 'radarState', 'carControl', 'longitudinalPlan', 'carrotNavi'))
    self.alive = dict.fromkeys(self, True)
    self.valid = dict.fromkeys(self, True)
    self.seen = dict.fromkeys(self, True)
    self.recv_frame = dict.fromkeys(self, 12)
    self.recv_time = dict.fromkeys(self, 10.)
    self.logMonoTime = dict.fromkeys(self, 10_000_000_000)


@pytest.fixture
def scene():
  sm = RoadMessages()
  car = sm['carState']
  car.canValid, car.speedLimit = True, 80
  marking = car.pv5LaneMarking
  marking.displayMonoTime = 10_000_000_000
  marking.leftDisplayCode, marking.rightDisplayCode = 0, 1
  model = sm['modelV2']
  model.laneLineProbs = [0., .95, .95, 0.]
  for line, offset in zip(model.init('laneLines', 4), (-5., -1.8, 1.8, 5.), strict=True):
    line.x, line.y = [0., 10., 20.], [offset] * 3
  model.position.x, model.position.y = [0., 10., 20.], [0.] * 3
  lead = sm['radarState'].leadOne
  sm['radarState'].mdMonoTime = sm.logMonoTime['modelV2']
  lead.status, lead.radar, lead.radarTrackId = True, True, 7
  lead.dRel, lead.yRel = 18., 2.
  sm['carControl'].longActive = True
  plan = sm['longitudinalPlan']
  plan.modelMonoTime = sm.logMonoTime['modelV2']
  plan.deprecated.radarStateMonoTime = sm.logMonoTime['radarState']
  plan.longitudinalPlanSource = 'lead0'
  sm['liveTracks'].points = [
    {'trackId': 7, 'dRel': 18., 'yRel': 2., 'measured': True},
    {'trackId': 8, 'dRel': 30., 'yRel': -2., 'measured': True},
    {'trackId': 9, 'dRel': 34., 'yRel': 0., 'measured': False},
  ]
  return road.Pv5RoadView(), rl.Rectangle(0, 0, 1000, 500), SimpleNamespace(sm=sm, started_frame=8, is_metric=True)


def test_confirmed_paint_and_radar_orientation(scene):
  view, rect, ui = scene
  view._sample(rect, ui, 10.)
  assert len(view._path) == 2 and not view._unknown
  assert len([(p, q) for p, q in view._segments if p.x < 500]) > 2  # dashes
  assert len([(p, q) for p, q in view._segments if p.x > 500]) == 2
  assert len(view._tracks) == 1
  assert view._lead.x < 500 < view._tracks[0].x
  assert view._caption == '제한 80 km/h'
  ui.is_metric = False
  view._sample(rect, ui, 10.)
  assert view._caption == '제한 50 mph'


def test_stale_or_invalid_input_removes_only_affected_layer(scene):
  view, rect, ui = scene
  sm = ui.sm
  sm['carState'].pv5LaneMarking.displayMonoTime -= 300_000_000
  sm['radarState'].radarErrors.canError = True
  sm.logMonoTime['liveTracks'] -= 300_000_000
  view._sample(rect, ui, 10.)
  assert not view._segments and len(view._unknown) == 4 and len(view._path) == 2
  assert view._lead is None and not view._tracks
  view._sample(rect, ui, 11.)
  assert not (view._segments or view._unknown or view._tracks or view._path or view._caption or view._lead)


def test_supported_empty_radar_display_keeps_raw_points_hidden(scene):
  view, rect, ui = scene
  ui.sm['liveTracks'].hasDisplayData = True
  view._sample(rect, ui, 10.)
  assert not view._tracks and view._lead is not None


def test_rate_limited_geometry_and_resize(scene, monkeypatch):
  view, rect, ui = scene
  for draw in ('draw_rectangle_rec', 'draw_line_ex', 'draw_rectangle_rounded', 'draw_circle_v'):
    monkeypatch.setattr(road.rl, draw, lambda *args: None)
  monkeypatch.setattr(road, 'draw_text_ui_style', lambda *args, **kwargs: None)
  times = []
  sample = view._sample
  def record(rect, ui, now):
    times.append(now)
    sample(rect, ui, now)
  monkeypatch.setattr(view, '_sample', record)
  for now in (10.16, 10.25, 10.35, 10.45):
    view.render(rect, ui, now, compact=True)
  assert times == [10.16, 10.45]
  view.render(rl.Rectangle(10, 0, 850, 400), ui, 10.46, compact=True)
  assert times[-1] == 10.46


def test_hud_uses_fresh_measured_tracks_and_both_leads(scene):
  _, _, ui = scene
  sm = ui.sm
  # Layout 8 reads normal liveTracks, even if the independent ARS list is
  # marked present but empty. Source 7 also appears as the measured lead.
  sm['liveTracks'].hasDisplayData = True
  lead2 = sm['radarState'].leadTwo
  lead2.status, lead2.radar, lead2.radarTrackId = True, True, 19
  lead2.dRel, lead2.yRel, lead2.vLead = 28., -3., 10.
  state, _, follow = hud._scene_input(ui, 10.)
  assert [obj.label for obj in state.detected_vehicles] == ['L1', 'L2']
  assert [obj.front_track_id for obj in state.radar_points] == [8]
  assert state.detected_vehicles[0].front_track_id == 7 and follow == 'L1'
  assert state.detected_vehicles[0].lateral_m < 0 < state.detected_vehicles[1].lateral_m
  assert state.radar_points[0].lateral_m > 0
  assert [line.style for line in state.lanes] == ['dashed', 'solid']

  sm.logMonoTime['modelV2'] -= 260_000_000
  state, _, _ = hud._scene_input(ui, 10.)
  assert not state.lanes and not state.model_path and state.radar_points
  sm.logMonoTime['liveTracks'] -= 210_000_000
  sm['radarState'].radarErrors.radarFault = True
  state, _, _ = hud._scene_input(ui, 10.)
  assert not state.radar_points and not state.detected_vehicles


def test_hud_road_view_refreshes_geometry_and_settings_at_bounded_rates(scene, monkeypatch):
  _, rect, ui = scene
  settings = {'ClusterHudTheme': 'dark', 'ClusterHudCameraViewMode': 1, 'ClusterHudRadarInfo': 4}
  reads, times = [], []
  def get_param(name):
    reads.append(name)
    return settings.get(name)
  ui.params = SimpleNamespace(get=get_param)
  ui.sm['radarState'].leadOne.vLead = 12.
  view = hud.Pv5HudRoadView()
  draw = SimpleNamespace(DrawTriangleStrip=lambda *args: None)
  monkeypatch.setattr(hud.rl, 'rl', draw)
  monkeypatch.setattr(hud.rl, 'is_window_ready', lambda: False)
  monkeypatch.setattr(hud.rl, 'draw_rectangle_rec', lambda *args: None)
  monkeypatch.setattr(hud.rl, 'draw_line_ex', lambda *args: None)
  monkeypatch.setattr(hud, 'draw_text_ui_style', lambda *args, **kwargs: None)
  sample = view._sample
  def record(rect, ui, now, early):
    times.append(now)
    sample(rect, ui, now, early)
  monkeypatch.setattr(view, '_sample', record)
  for now in (10., 10.05, 10.1, 10.14):
    view.render(rect, ui, now)
  assert times == [10., 10.14]
  assert reads == ['ClusterHudTheme', 'ClusterHudRadarDisplay', 'ClusterHudRadarSourceColor']
  distance, speed = [line for line in view._labels if line[0] != '추종'][:2]
  assert distance[0] == '18 m' and speed[0] == '43 km/h'
  assert distance[1] == speed[1] and distance[2] < speed[2]
  assert len(view._highlights) == 3
  view.render(rl.Rectangle(500, 0, 500, 500), ui, 10.16)
  assert times[-1] == 10.16 and len(reads) == 3
  view.render(rect, ui, 11.1)
  assert reads[3:] == reads[:3]
  assert not view._has_data and not view._draw_strips and not view._draw_markers and not view._labels


def test_hud_shows_edge_only_scene_using_model_distance_and_confidence(scene):
  _, rect, ui = scene
  sm = ui.sm
  sm.valid['radarState'] = sm.valid['liveTracks'] = False
  model = sm['modelV2']
  model.laneLineProbs = [0.] * 4
  model.position.x = model.position.y = []
  model.roadEdgeStds = [.18, 1.5]
  left, right = model.init('roadEdges', 2)
  left.x, left.y = [0., 10., 20.], [-4.] * 3
  right.x, right.y = [0., 10., 20.], [4.] * 3
  model.meta.distanceToRoadEdgeLeft = .75
  model.meta.distanceToRoadEdgeRight = .5
  state, _, _ = hud._scene_input(ui, 10.)
  assert state.left_road_edge_distance_m == .75
  assert state.left_road_edge_confidence == pytest.approx(.91)
  assert not state.right_road_edge_points and state.right_road_edge_distance_m is None
  view = hud.Pv5HudRoadView()
  view._sample(rect, ui, 10.)
  assert view._has_data
  assert any(color.r > 2 * color.g and color.r > 2 * color.b for _, _, color in view._draw_strips)


@pytest.mark.parametrize(('camera', 'info'), [(0, 4), (1, 2), (4, 0)])
@pytest.mark.parametrize(('width', 'metric'), [(1080, True), (540, False)])
def test_bottom_view_labels_vehicles_only_regardless_of_external_hud(scene, monkeypatch, camera, info, width, metric):
  _, _, ui = scene
  ui.params = {'ClusterHudCameraViewMode': camera, 'ClusterHudRadarInfo': info}
  ui.is_metric = metric
  ui.sm['radarState'].leadOne.vLead = 12.
  ui.sm['liveTracks'].points = [dict(trackId=61, measured=True, dRel=22., yRel=-6.8, vLead=0.)]
  original = hud.build_cluster_scene
  def check_scene(state, **kwargs):
    rendered = original(state, **kwargs)
    assert state.camera_view_mode == 1 and state.radar_info_mode == 2
    assert rendered.camera.fovy_deg == 44.
    return rendered
  monkeypatch.setattr(hud, 'build_cluster_scene', check_scene)
  view = hud.Pv5HudRoadView()
  view._sample(rl.Rectangle(0, 0, width, 620), ui, 10.)
  assert len(view._draw_markers) == 1
  assert [line[0] for line in view._labels] == ['추종', '18 m' if metric else '59 ft', '43 km/h' if metric else '27 mph']


def test_hud_label_layout_reserves_lead_one_and_hides_collisions():
  view = hud.Pv5HudRoadView()
  point = rl.Vector2(500., 200.)
  view._labels = [
    (hud.ORDINARY, 6., point, '6 m', '19 km/h', '', None),
    (hud.FOLLOWING, 15., point, '15 m', '52 km/h', '추종', None),
    (hud.CUT_IN, 18., rl.Vector2(650., 200.), '18 m', '21 km/h', '끼어들기 후보', 236.),
    (hud.ORDINARY, 26., rl.Vector2(850., 200.), '26 m', '28 km/h', '', None),
  ]
  view._layout_labels(rl.Rectangle(0., 0., 1000., 500.))
  assert [text for text, *_ in view._labels] == ['추종', '15 m', '52 km/h', '끼어들기 후보', '18 m', '21 km/h', '26 m', '28 km/h']
  sizes = {text: size for text, _, _, size, _ in view._labels}
  assert sizes['15 m'] == sizes['18 m'] > sizes['26 m']
  assert sizes['52 km/h'] == sizes['21 km/h'] > sizes['28 km/h']
  assert next(y for text, _, y, _, _ in view._labels if text == '끼어들기 후보') > 236.


@pytest.mark.parametrize('mode', [0, 1])
@pytest.mark.parametrize('left,width', [(0, 1080), (540, 540)])
def test_bonnet_meets_path_origin_inside_each_road_tile(scene, mode, left, width):
  wrapper, _, ui = scene
  ui.params = {'ClusterHudCameraViewMode': mode}
  rect = rl.Rectangle(left, 18, width, 620)
  view = wrapper._drive_view = hud.Pv5HudRoadView()
  view._sample(rect, ui, 10.)
  points, = [points for points, _, color in view._draw_strips if (color.r, color.g, color.b) == view._theme.muted]
  xs, ys = [p.x for p in points], [p.y for p in points]
  assert min(xs) > rect.x and max(xs) < rect.x + rect.width
  assert (min(xs) + max(xs)) / 2 == pytest.approx(rect.x + rect.width / 2)
  assert min(ys) == pytest.approx(rect.y + hud.BUMPER_SCREEN_Y * rect.height)
  assert max(ys) == pytest.approx(rect.y + rect.height)
  path_color = view._theme.path_body
  path_y = [p.y for strip, _, color in view._draw_strips
            if (color.r, color.g, color.b, color.a) == path_color for p in strip]
  assert max(path_y) == pytest.approx(min(ys), abs=1.)
  view._sample(rect, ui, 11.)
  assert not view._has_data and not view._draw_strips
  wrapper.close()
  assert wrapper._drive_view is None


@pytest.mark.parametrize('target', [10, 15, 20, 25, 30])
def test_hud_road_refresh_uses_selected_target_and_immediate_bsd(scene, monkeypatch, target):
  _, rect, ui = scene
  view = hud.Pv5HudRoadView()
  times = []
  early = [False, False]
  monkeypatch.setattr(view, '_sample', lambda _rect, _ui, now, _early: times.append(now))
  monkeypatch.setattr(hud, '_early_bsd_sides', lambda *_: tuple(early))
  monkeypatch.setattr(hud.rl, 'draw_rectangle_rec', lambda *_: None)
  text = []
  monkeypatch.setattr(hud, 'draw_text_ui_style', lambda label, *args, **kwargs: text.append(label))
  ui_rate = max(20, target)
  for i in range(ui_rate + 1):
    view.render(rect, ui, 10. + i / ui_rate, target)
  assert len(times) == target + 1
  assert f'목표 {target} FPS' in text
  early[0] = True
  view.render(rect, ui, 11.001, target)
  assert times[-1] == 11.001
  early[0] = False
  view.render(rect, ui, 11.002, target)
  assert times[-1] == 11.002
  view.render(rect, ui, 11.003, target)
  assert times[-1] == 11.002
  view.render(rl.Rectangle(rect.x, rect.y, rect.width / 2, rect.height), ui, 11.004, target)
  assert times[-1] == 11.004
  view.render(rect, ui, 12., 15)
  assert times[-1] == 12.
  view.render(rect, ui, 11., 15)
  assert times[-1] == 11.


def test_hud_road_reuses_projection_on_equal_input(scene):
  _, rect, ui = scene
  view = hud.Pv5HudRoadView()
  view._sample(rect, ui, 10.)
  initial_strips = view._draw_strips
  assert initial_strips
  view._sample(rect, ui, 10.)
  assert view._draw_strips is initial_strips
  view._sample(rl.Rectangle(rect.x, rect.y, rect.width / 2, rect.height), ui, 10.)
  assert view._draw_strips is not initial_strips


def test_real_pv5_projects_front_with_corner_and_keeps_native_lead(scene):
  _, _, ui = scene
  ui.CP = SimpleNamespace(notCar=False, carFingerprint='KIA_PV5')
  sm = ui.sm
  model, tracks = sm['modelV2'], sm['liveTracks']
  model.timestampEof = tracks.pv5FrontScanMonoTime = sm.logMonoTime['liveTracks']
  model.laneLineStds = [.1] * 4
  model.laneLineProbs = [.9] * 4
  model.roadEdgeStds = [1., 1.]
  model.init('roadEdges', 2)
  tracks.points = [
    {'trackId': 32, 'dRel': 13., 'yRel': -3., 'radarSource': 'frontRadar', 'measured': True},
    {'trackId': 33, 'dRel': 14., 'yRel': 1.8, 'radarSource': 'frontRadar', 'measured': True},
    {'trackId': 70, 'dRel': 2., 'yRel': -2., 'radarSource': 'corner235', 'measured': True},
  ]
  state, _, follow = hud._scene_input(ui, 10.)
  assert state.is_real_pv5 and follow == 'L1'
  front = {p.front_track_id: p for p in state.radar_points if p.front_track_id is not None}
  assert front[32].lane_relation == 'right_adjacent' and front[32].lateral_m == 3.
  assert front[33].lane_relation == 'unknown'
  assert any(p.source == 'cornerRadar' for p in state.radar_points)
  scene_objects = hud.build_cluster_scene(state)
  assert any(v.front_track_id == 32 and v.lateral_m == 3. for v in scene_objects.vehicles)
  assert any(p.front_track_id == 33 for p in scene_objects.radar_points)
  assert all(v.front_track_id != 33 for v in scene_objects.vehicles)
  tracks.pv5FrontScanMonoTime -= 201_000_000
  state, _, follow = hud._scene_input(ui, 10.)
  assert [p.source for p in state.radar_points] == ['cornerRadar'] and follow == 'L1'


@pytest.mark.parametrize('width', (480, 960, 1920))
def test_real_pv5_ego_body_uses_native_faces_inside_tile(scene, monkeypatch, width):
  _, _, ui = scene
  ui.CP = SimpleNamespace(notCar=False, carFingerprint='KIA_PV5')
  view = hud.Pv5HudRoadView()
  rect = rl.Rectangle(20, 10, width, 480)
  ego = []
  original = view._add_vehicle
  def capture(project, vehicle):
    bounds = original(project, vehicle)
    if not vehicle.source and not vehicle.label:
      ego.append(bounds)
    return bounds
  monkeypatch.setattr(view, '_add_vehicle', capture)
  view._sample(rect, ui, 10.)
  assert len(ego) == 1
  box = ego[0]
  assert 0 < box.width < rect.width and 0 < box.height < rect.height
  assert rect.x < box.x < box.x + box.width < rect.x + rect.width
  assert rect.y + rect.height * .5 < box.y < box.y + box.height < rect.y + rect.height
