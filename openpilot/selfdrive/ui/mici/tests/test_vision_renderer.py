import importlib.util
import json
from pathlib import Path
import sys
import time
from types import SimpleNamespace

import numpy as np
import pytest

from openpilot.selfdrive.ui.tests.test_carrot_model_renderer_lane_visibility import model_renderer_module as model_renderer_module
from openpilot.selfdrive.ui.tests.test_vision_status import NOW, packet


def load_module(monkeypatch, name, path):
  spec = importlib.util.spec_from_file_location(name, path)
  module = importlib.util.module_from_spec(spec)
  monkeypatch.setitem(sys.modules, name, module)
  spec.loader.exec_module(module)
  return module


@pytest.fixture
def mici_modules(model_renderer_module, monkeypatch):
  shared = model_renderer_module
  ui = sys.modules['openpilot.selfdrive.ui.ui_state']
  ui.UIStatus = SimpleNamespace(DISENGAGED=0, ENGAGED=1, OVERRIDE=2)
  application = sys.modules['openpilot.system.ui.lib.application']
  application.FontWeight.MEDIUM = 1
  monkeypatch.setitem(sys.modules, 'openpilot.system.ui.lib.multilang', SimpleNamespace(tr=lambda text: text))
  monkeypatch.setitem(sys.modules, 'openpilot.system.ui.lib.text_measure', SimpleNamespace(measure_text_cached=lambda *_args: shared.rl.Vector2(30, 13)))
  directory = Path(__file__).parents[1] / 'onroad'
  model = load_module(monkeypatch, '_test_mici_vision_model', directory / 'model_renderer.py')
  vision = load_module(monkeypatch, '_test_mici_vision_status', directory / 'vision_renderer.py')
  return model, vision


def test_mici_draws_classified_dashes_and_double_yellow(mici_modules):
  module, _ = mici_modules
  renderer = object.__new__(module.ModelRenderer)
  line = np.array([[x, 0, 0] for x in range(0, 61, 2)], dtype=np.float32)
  renderer._lane_lines = [module.ModelPoints(raw_points=line.copy()) for _ in range(4)]
  renderer._road_edges = []
  renderer._path = module.ModelPoints(raw_points=line.copy())
  renderer._lane_line_probs = np.ones(4, dtype=np.float32)
  renderer._lane_marking_segments = [[] for _ in range(4)]
  renderer._map_line_to_polygon = lambda points, *_args, **_kwargs: points[:, :2]
  renderer._acceleration_x = []
  renderer._acceleration_x_filter = renderer._acceleration_x_filter2 = SimpleNamespace(update=lambda *_args: None)
  renderer._display_clock = SimpleNamespace(update_filter=lambda *_args: None)
  renderer._experimental_mode = False
  renderer._path_offset_z = 0
  renderer._update_model(None, line[:, 0], SimpleNamespace(leftLaneLine=24, rightLaneLine=0))
  assert len(renderer._lane_marking_segments[1]) == 2
  assert len(renderer._lane_marking_segments[2]) > 2
  assert all(np.ptp(points[:, 0]) <= module.lane_dash_segments(line, 60)[0][-1, 0] + 0.01 for points in renderer._lane_marking_segments[2])


@pytest.mark.parametrize('left,right,valid,expected_sides', [(True, False, True, 1), (True, True, True, 2), (False, False, True, 0), (True, False, False, 0)])
def test_mici_blindspot_is_independent_of_radar(mici_modules, monkeypatch, left, right, valid, expected_sides):
  module, _ = mici_modules
  renderer = object.__new__(module.ModelRenderer)
  renderer._path = module.ModelPoints(raw_points=np.array([[x, 0, 0] for x in range(0, 61, 2)], dtype=np.float32))
  renderer._car_space_transform = np.eye(3)
  renderer._clip_region = None
  renderer._rect = None
  calls = []
  monkeypatch.setattr(module, 'project_blindspot_barrier', lambda *args: calls.append(args) or np.empty((0, 2)))
  car_valid = valid
  class SM(dict):
    valid = {'carState': car_valid, 'modelV2': True}
    alive = {'carState': True, 'modelV2': True}
  renderer._draw_blindspots(SM(carState=SimpleNamespace(leftBlindspot=left, rightBlindspot=right)))
  assert len(calls) == expected_sides


@pytest.mark.parametrize(
  "side,oem,vision,expected_rgb",
  [
    ("left", True, False, (255, 215, 0)),
    ("left", False, True, (64, 156, 255)),
    ("left", True, True, (255, 128, 128)),
    ("right", False, True, (64, 156, 255)),
    ("right", True, True, (255, 128, 128)),
  ],
)
def test_mici_blindspot_wall_color_reflects_source(mici_modules, monkeypatch, side, oem, vision, expected_rgb):
  module, _ = mici_modules
  renderer = object.__new__(module.ModelRenderer)
  renderer._path = module.ModelPoints(raw_points=np.array([[x, 0, 0] for x in range(0, 61, 2)], dtype=np.float32))
  renderer._car_space_transform = np.eye(3)
  renderer._clip_region = None
  renderer._rect = None
  monkeypatch.setattr(module, "project_blindspot_barrier", lambda *_args: np.arange(12, dtype=np.float32).reshape(6, 2))
  colors = []
  monkeypatch.setattr(module, "draw_polygon", lambda _rect, _quad, color: colors.append((color.r, color.g, color.b)))

  class SM(dict):
    valid = {"carState": True, "modelV2": True, "customReservedRawData1": True}
    alive = {"carState": True, "modelV2": True}

  car_state = SimpleNamespace(
    leftBlindspot=side == "left", rightBlindspot=side == "right",
  )
  sources = json.dumps({
    "type": "xiaogeBlindspotSources",
    "version": 1,
    "receivedMonoTimeNanos": time.monotonic_ns(),
    "left": {"oem": oem if side == "left" else False, "vision": vision if side == "left" else False},
    "right": {"oem": oem if side == "right" else False, "vision": vision if side == "right" else False},
  }).encode()
  renderer._draw_blindspots(SM(carState=car_state, customReservedRawData1=sources))

  assert colors and all(color == expected_rgb for color in colors)


@pytest.mark.parametrize('enabled,detected,clear_side,expected', [
  (False, True, '', 'BSD'), (True, False, '', 'STANDBY'),
  (True, False, 'left', 'NO DETECTION'), (True, True, 'left', 'DETECTED'),
])
def test_mici_status_preserves_oem_warning_and_never_assumes_clear(mici_modules, monkeypatch, enabled, detected, clear_side, expected):
  module, vision = mici_modules
  renderer = vision.VisionRenderer()
  renderer._packet = packet(side=clear_side)
  texts = []
  renderer._text = lambda text, *args: texts.append(text)
  class SM(dict):
    valid = {'carState': True}
    alive = {'carState': True}
    recv_frame = {'carState': 10}
  monkeypatch.setattr(vision, 'ui_state', SimpleNamespace(started=True, started_frame=1, share_data=enabled,
                                                        sm=SM(carState=SimpleNamespace(leftBlindspot=detected, rightBlindspot=False))))
  monkeypatch.setattr(vision.time, 'monotonic_ns', lambda: NOW)
  renderer._render(module.rl.Rectangle(0, 0, 476, 240))
  assert expected in texts
  if not enabled:
    assert 'VISION' not in texts
  elif detected or clear_side:
    assert 'BSD L' in texts


def test_mici_status_card_clears_speed_and_gear(mici_modules, monkeypatch):
  module, vision = mici_modules
  renderer = vision.VisionRenderer()
  rectangles = []
  renderer._text = lambda *_args: None
  monkeypatch.setattr(vision.rl, 'draw_rectangle_rounded', lambda rect, *_args: rectangles.append(rect))
  class SM(dict):
    valid = {'carState': False}
    alive = {'carState': False}
    recv_frame = {'carState': 0}
  monkeypatch.setattr(vision, 'ui_state', SimpleNamespace(started=True, started_frame=1, share_data=True, sm=SM()))
  renderer._render(module.rl.Rectangle(0, 0, 476, 240))
  card = rectangles[-1]
  # Actual HUD speed panel ends at 317; the gear box extends to 373.
  assert card.x > 373
  # Match the approved DM/vision column at x=382 with a 10px right margin.
  assert card.x + card.width <= 476 - 10
  assert card.y + card.height <= 240 - 18


def test_mici_refreshes_pv5_oem_style_without_a_new_model_frame(mici_modules, monkeypatch):
  module, _ = mici_modules
  renderer = object.__new__(module.ModelRenderer)
  line = np.array([[0, 0, 0], [40, 0, 0]], dtype=np.float32)
  renderer._lane_lines = [module.ModelPoints(raw_points=line + [0, i, 0]) for i in range(4)]
  renderer._road_edges = []
  renderer._path = module.ModelPoints(raw_points=line)
  renderer._lane_line_probs = np.ones(4, dtype=np.float32)
  renderer._lane_marking_segments = [[] for _ in range(4)]
  renderer._map_line_to_polygon = lambda points, *_args, **_kwargs: points[:, :2]
  renderer._display_clock = SimpleNamespace(tick=lambda: None, update_filter=lambda *_args: None)
  renderer._torque_filter = renderer._acceleration_x_filter = renderer._acceleration_x_filter2 = None
  renderer._acceleration_x = []
  renderer._params_frame = renderer._radar_frame = renderer._model_frame = 1
  renderer._transform_dirty = renderer._longitudinal_control = False
  renderer._last_pv5_lane_codes = None
  renderer._draw_blindspots = lambda _sm: None
  renderer._rect = module.rl.Rectangle(0, 0, 640, 480)
  renderer._overlay_state = SimpleNamespace(key=0, enabled=True, urgent=False)

  class SM(dict):
    valid = {"carState": True, "radarState": False, "carParams": True}
    alive = {"carState": True}
    recv_frame = dict.fromkeys(("liveCalibration", "carParams", "radarState", "modelV2"), 1)

  sm = SM(carOutput=SimpleNamespace(actuatorsOutput=SimpleNamespace(torque=0)),
          carParams=SimpleNamespace(notCar=False, carFingerprint="KIA_PV5"),
          selfdriveState=SimpleNamespace(experimentalMode=False), liveCalibration=SimpleNamespace(height=[]), modelV2=None,
          carState=SimpleNamespace(canValid=True, canTimeout=False, leftLaneLine=24, rightLaneLine=20,
                                   pv5LaneMarking=SimpleNamespace(displayMonoTime=NOW, leftDisplayCode=1, rightDisplayCode=0)))
  monkeypatch.setattr(module, "ui_state", SimpleNamespace(CP=None, sm=sm, started_frame=1, show_radar_info=0,
                                                         status=module.UIStatus.DISENGAGED))
  draws, keys = [], []
  monkeypatch.setattr(module, "draw_polygon",
                      lambda _rect, polygon, color: draws.append((int(polygon[0, 1]), (color.r, color.g, color.b))))

  def draw(rect, callback, key, **_kwargs):
    keys.append(key)
    callback(rect)

  renderer._overlay = SimpleNamespace(draw=draw)
  monkeypatch.setattr(module.time, "monotonic_ns", lambda: NOW)
  renderer._render(renderer._rect)
  assert draws.count((1, (255, 255, 255))) == 1
  assert draws.count((2, (255, 255, 255))) > 1

  draws.clear()
  monkeypatch.setattr(module.time, "monotonic_ns", lambda: NOW + 250_000_001)
  renderer._render(renderer._rect)
  assert keys[1] != keys[0]
  assert draws == [(side, module.UNKNOWN_LANE_COLOR) for side in range(4)]
