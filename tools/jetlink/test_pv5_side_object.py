from types import SimpleNamespace as NS
import json

import pytest

import hud_protocol as protocol
from hud_bsd import side_object_mask, warning_sides
from openpilot.cereal import car
from openpilot.common.pv5_bsd_display import side_observation


BOOT = 105_000_000_000


def sample():
  cs = car.CarState.new_message(canValid=True, gearShifter='drive', vEgoRaw=1.5, pv5SideObjectMask=3,
                                pv5SideObjectMonoTime=BOOT, pv5OemBlindspotValid=True, pv5OemBlindspotMonoTime=BOOT)
  return cs


def test_side_presence_does_not_replace_or_generate_blindspot_warnings():
  cs = sample()
  assert side_observation(cs, BOOT) == (3, 150_000_000)
  cs.pv5OemBlindspotLeft = True
  assert side_observation(cs, BOOT + 1) == (2, 149_999_999)
  cs.rightBlindspot = True
  assert side_observation(cs, BOOT) is None
  assert not cs.leftBlindspot and not cs.pv5OemBlindspotRight
  assert side_observation(NS(), BOOT) is None


@pytest.mark.parametrize('key,value', [('gearShifter', 'reverse'), ('gearShifter', 'park'), ('canValid', False),
                                      ('canTimeout', True), ('vEgoRaw', 1.51), ('vEgoRaw', float('nan')),
                                      ('pv5SideObjectMask', 4), ('pv5SideObjectMonoTime', BOOT + 1),
                                      ('pv5OemBlindspotMonoTime', BOOT - 1), ('pv5OemBlindspotValid', False)])
def test_invalid_side_sample(key, value):
  cs = sample()
  setattr(cs, key, value)
  assert side_observation(cs, BOOT) is None


def test_pv5_only_source_and_distinct_clock_domains():
  class SM(dict):
    alive = valid = dict(carState=True, carParams=True)
    recv_time = dict(carState=99.99)
    logMonoTime = dict(carState=99_990_000_000)

  builder = object.__new__(protocol.SnapshotBuilder)
  cp = NS(carFingerprint='KIA_PV5', notCar=False)
  builder.sm = SM(carParams=cp, carState=sample())
  assert builder.side_object(100., BOOT) == (3, 150_000_000)
  assert builder.side_object(100., BOOT + 150_000_000) is None
  assert builder.side_object(100.2, BOOT) is None
  cp.notCar = True
  assert builder.side_object(100., BOOT) is None
  cp.notCar, cp.carFingerprint = False, 'KIA_EV6'
  assert builder.side_object(100., BOOT) is None


def packet(hint):
  return dict(sent=10., received=dict(carState=9.99), valid=dict(carState=True), alive=dict(carState=True),
              pv5_side_object=hint)


def test_queue_and_receiver_expiry_and_old_packets(monkeypatch):
  record = packet([1, 100_000_000])
  body = protocol.encode_snapshot(record)
  aged = json.loads(protocol.age_warning_packet(body, 10.06))
  assert aged['pv5_side_object'] == [1, 40_000_000]
  assert side_object_mask((20., aged), 20.039) == 1
  assert side_object_mask((20., aged), 20.04) == 0
  assert side_object_mask((20., aged), 19.99) == 0
  empty = NS(left_blindspot=False, right_blindspot=False)
  assert warning_sides(empty, (20., aged), 20.01, include_early=True) == (False, False)
  assert 'pv5_side_object' not in json.loads(protocol.age_warning_packet(body, 10.1))
  assert 'pv5_side_object' not in json.loads(protocol.age_warning_packet(body, 9.9))
  monkeypatch.setattr(protocol, 'HUD_SNAPSHOT_LIMIT', len(body) - 1)
  old = json.loads(protocol.encode_snapshot(record))
  assert 'pv5_side_object' not in old
  assert side_object_mask((20., old), 20.) == 0


@pytest.mark.parametrize('hint', [[], None, [True, 1], [4, 1], [3, 0], [3, 150_000_001], [2, True]])
def test_malformed_side_hints(hint):
  assert side_object_mask((20., packet(hint)), 20.) == 0
  assert 'pv5_side_object' not in json.loads(protocol.age_warning_packet(protocol.encode_snapshot(packet(hint)), 10.))


def test_presence_is_silent_cyan_at_physical_edges_and_yields_to_alerts(monkeypatch):
  import hud_health as hud
  renderer = object.__new__(hud.HealthRenderer)
  renderer.width, renderer.height, renderer.language = 1920, 480, 'ko'
  renderer.host_health, renderer.host_telemetry_drawn = {'severity': 'ok'}, True
  renderer._side_object_mask = 3
  labels, bars = [], []
  renderer._draw_text = lambda *a, **kw: labels.append(a)
  renderer._draw_inference_timing = lambda: None
  for name in ('rl_push_matrix', 'rl_pop_matrix', 'rl_scalef'):
    monkeypatch.setattr(hud.rl, name, lambda *a: None)
  monkeypatch.setattr(hud.rl, 'draw_rectangle', lambda *a: bars.append(a[:4]))
  monkeypatch.setattr(hud.ClusterUiRenderer, '_draw_alert_overlay', lambda *a: None)
  renderer._draw_alert_overlay(None)
  assert [label[:3] for label in labels] == [('옆 물체', 41, 240), ('옆 물체', 1879, 240)]
  assert labels[0][4] == (106, 231, 245)
  assert bars[1] == (0, 218, 5, 44) and bars[3] == (1915, 218, 5, 44)
  labels.clear()
  bars.clear()
  renderer._draw_alert_overlay(NS(size=3, status=2, text1='TAKE OVER', text2=''))
  assert not labels and not bars


@pytest.mark.parametrize('width,height', [(2100, 1020), (1880, 1040)])
def test_comma_observation_labels_follow_the_content_edges(width, height):
  import ast
  from pathlib import Path
  from openpilot.selfdrive.ui.onroad.pv5_driving_view import layout_scale

  # Use the onroad draw method without CameraView, a device connection or GL.
  source = Path(__file__).resolve().parents[2] / 'openpilot/selfdrive/ui/onroad/augmented_road_view.py'
  node = next(n for n in ast.walk(ast.parse(source.read_text(encoding='utf8')))
              if isinstance(n, ast.FunctionDef) and n.name == '_draw_side_observation')
  boxes, labels = [], []
  rl = NS(Color=lambda *v: v, Rectangle=lambda *r: r, draw_rectangle_rec=lambda r, c: boxes.append(r))
  namespace = dict(rl=rl, layout_scale=layout_scale, layout_label=lambda *a: labels.append(a))
  exec(compile(ast.Module(body=[node], type_ignores=[]), str(source), 'exec'), namespace)
  view = NS(_content_rect=NS(x=20, y=20, width=width, height=height), _pv5_font=None)
  for mask in range(4):
    labels.clear()
    boxes.clear()
    namespace['_draw_side_observation'](view, mask)
    assert len(labels) == mask.bit_count() and len(boxes) == 2 * len(labels)
    assert sum(1 if label[1] < 20 + width / 2 else 2 for label in labels) == mask
    assert all(20 <= x < x + w <= width + 20 and 20 <= y < y + h <= height + 20 for x, y, w, h in boxes)
