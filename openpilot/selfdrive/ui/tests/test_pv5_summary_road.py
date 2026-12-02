from types import SimpleNamespace

import pyray as rl
import pytest

from openpilot.cereal import log
from openpilot.selfdrive.ui.onroad import pv5_hud_road as hud
from openpilot.selfdrive.ui.onroad import pv5_summary_road as road


class RoadMessages(dict):
  def __init__(self):
    super().__init__((name, log.Event.new_message().init(name)) for name in
                     ('carState', 'modelV2', 'liveTracks', 'radarState', 'carrotNavi'))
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
  lead.status, lead.radar, lead.radarTrackId = True, True, 7
  lead.dRel, lead.yRel = 18., 2.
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
  state, _ = hud._scene_input(ui, 10.)
  assert [obj.label for obj in state.detected_vehicles] == ['L1', 'L2']
  assert [obj.front_track_id for obj in state.radar_points] == [7, 8]
  assert state.detected_vehicles[0].lateral_m < 0 < state.detected_vehicles[1].lateral_m
  assert state.radar_points[0].lateral_m < 0 < state.radar_points[1].lateral_m
  assert [line.style for line in state.lanes] == ['dashed', 'solid']

  sm.logMonoTime['modelV2'] -= 260_000_000
  state, _ = hud._scene_input(ui, 10.)
  assert not state.lanes and not state.model_path and state.radar_points
  sm.logMonoTime['liveTracks'] -= 210_000_000
  sm['radarState'].radarErrors.radarFault = True
  state, _ = hud._scene_input(ui, 10.)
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
  monkeypatch.setattr(hud.rl, 'draw_rectangle_rec', lambda *args: None)
  monkeypatch.setattr(hud.rl, 'draw_line_ex', lambda *args: None)
  monkeypatch.setattr(hud, 'draw_text_ui_style', lambda *args, **kwargs: None)
  sample = view._sample
  def record(rect, ui, now):
    times.append(now)
    sample(rect, ui, now)
  monkeypatch.setattr(view, '_sample', record)
  for now in (10., 10.05, 10.1, 10.15):
    view.render(rect, ui, now)
  assert times == [10., 10.15] and len(reads) == 5
  assert view._settings['camera_view_mode'] == 1 and view._settings['radar_info_mode'] == 4
  distance, speed = view._labels[:2]
  assert distance[0] == '18 m' and speed[0] == '43 km/h'
  assert distance[1] == speed[1] and distance[2] < speed[2]
  assert len(view._lead_outline) == 4
  view.render(rl.Rectangle(500, 0, 500, 500), ui, 10.16)
  assert times[-1] == 10.16 and len(reads) == 5
  view.render(rect, ui, 11.1)
  assert len(reads) == 10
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
  state, _ = hud._scene_input(ui, 10.)
  assert state.left_road_edge_distance_m == .75
  assert state.left_road_edge_confidence == pytest.approx(.91)
  assert not state.right_road_edge_points and state.right_road_edge_distance_m is None
  view = hud.Pv5HudRoadView()
  view._sample(rect, ui, 10.)
  assert view._has_data
  assert any(color.r > 2 * color.g and color.r > 2 * color.b for _, _, color in view._draw_strips)


def test_hud_label_layout_reserves_lead_one_and_hides_collisions():
  view = hud.Pv5HudRoadView()
  point = rl.Vector2(500., 200.)
  view._labels = [
    (True, 6., point, '6 m', '19 km/h'),
    (False, 15., point, '15 m', '52 km/h'),
    (True, 18., rl.Vector2(650., 200.), '18 m', '21 km/h'),
  ]
  view._layout_labels(rl.Rectangle(0., 0., 1000., 500.))
  assert [text for text, *_ in view._labels] == ['15 m', '52 km/h', '18 m', '21 km/h']


def test_ego_sprite_loads_one_pose_and_releases_it_when_road_view_closes(monkeypatch):
  loaded, freed = [], []
  def load(filename):
    texture = SimpleNamespace(id=len(loaded) + 1, width=284, height=289)
    loaded.append((filename, texture))
    return texture
  monkeypatch.setattr(rl, 'is_window_ready', lambda: True)
  monkeypatch.setattr(rl, 'load_texture', load)
  monkeypatch.setattr(rl, 'is_texture_valid', lambda _: True)
  monkeypatch.setattr(rl, 'set_texture_filter', lambda *_: None)
  monkeypatch.setattr(rl, 'unload_texture', freed.append)
  wrapper = road.Pv5RoadView()
  view = wrapper._drive_view = hud.Pv5HudRoadView()
  anchor = rl.Vector2(300., 480.)
  for mode in (0, 0, 1, 1):
    assert view._place_ego(mode, anchor, 620.)
  assert [name.split('pv5_comma_ego_')[-1] for name, _ in loaded] == ['default.png', 'bottom.png']
  assert freed == [loaded[0][1]]
  wrapper.close()
  wrapper.close()
  assert wrapper._drive_view is None and view._ego_dest is None
  assert freed == [t for _, t in loaded]
