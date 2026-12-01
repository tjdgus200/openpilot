from types import SimpleNamespace

import pyray as rl
import pytest

from openpilot.cereal import log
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
  for line, offset in zip(model.init('laneLines', 4), (-5., -1.8, 1.8, 5.)):
    line.x, line.y = [0., 10., 20.], [offset] * 3
  model.position.x, model.position.y = [0., 10., 20.], [0.] * 3
  lead = sm['radarState'].leadOne
  lead.status, lead.radar, lead.radarTrackId = True, True, 7
  lead.dRel, lead.yRel = 18., 2.
  sm['liveTracks'].points = [dict(trackId=7, dRel=18., yRel=2., measured=True),
                             dict(trackId=8, dRel=30., yRel=-2., measured=True),
                             dict(trackId=9, dRel=34., yRel=0., measured=False)]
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
  for now in (10., 10.05, 10.10, 10.15):
    view.render(rect, ui, now)
  assert times == [10., 10.15]
  for now in (10.16, 10.25, 10.35, 10.45):
    view.render(rect, ui, now, compact=True)
  assert times[2:] == [10.16, 10.45]
  view.render(rl.Rectangle(10, 0, 850, 400), ui, 10.46, compact=True)
  assert times[-1] == 10.46
