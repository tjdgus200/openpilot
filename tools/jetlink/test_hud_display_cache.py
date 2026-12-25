"""PC invariants: caches are derived data, never a freshness authority."""
import base64
import json
import os
from types import SimpleNamespace as NS

import pytest

import hud_protocol as protocol
from cluster_battery import (
  HeatmapLabels, cell_voltage_profile, heat_color, module_temperature_profile, packet_from_metrics, panel_from_wire,
)


@pytest.fixture
def reader(tmp_path, monkeypatch):
  clock = [10.]
  monkeypatch.setattr(protocol, 'HUD_PACKET', tmp_path / 'packet')
  monkeypatch.setattr(protocol, '_cached_snapshot', None)
  monkeypatch.setattr(protocol, '_snapshot_signature', None)
  monkeypatch.setattr(protocol, '_next_snapshot_read', 0.)
  monkeypatch.setattr(protocol, '_event_snapshot', None)
  monkeypatch.setattr(protocol, '_event_bytes', {})
  monkeypatch.setattr(protocol, 'time', NS(monotonic=lambda: clock[0]))
  def write(value, stamp=9.99):
    tmp = tmp_path / 'new'
    tmp.write_bytes(protocol.HEADER.pack(stamp) + json.dumps(value).encode())
    os.replace(tmp, protocol.HUD_PACKET)
  return clock, write


def test_new_packet_at_cache_expiry_is_visible_without_a_waiting_frame(reader):
  clock, write = reader
  write({'version': 1, 'serial': 1}, stamp=10.)
  clock[0] = 10.490
  assert protocol.read_snapshot()[1]['serial'] == 1
  write({'version': 1, 'serial': 2}, stamp=10.495)
  clock[0] = 10.501  # Old packet expired inside the 20ms polling interval.
  assert protocol.read_snapshot() == (10.495, {'version': 1, 'serial': 2})
  clock[0] = 10.994
  assert protocol.read_snapshot()[1]['serial'] == 2
  clock[0] = 10.996
  assert protocol.read_snapshot() is None


def test_one_json_parse_for_unchanged_atomic_packet(reader, monkeypatch):
  clock, write = reader
  write({'version': 1, 'params': {}})
  loads = protocol.json.loads
  calls = []
  monkeypatch.setattr(protocol.json, 'loads', lambda data: calls.append(1) or loads(data))
  first = protocol.read_snapshot()
  for i in range(20):
    clock[0] = 10. + .021 * i
    assert protocol.read_snapshot() is first
  assert len(calls) == 1
  # Expire even when the next file check is throttled.
  clock[0] = 10.489
  assert protocol.read_snapshot() is first
  clock[0] = 10.491
  assert protocol.read_snapshot() is None


@pytest.mark.parametrize('warning', (1, 2, 3))
def test_steering_advisory_expires_and_legacy_snapshot_clears_it(reader, monkeypatch, warning):
  import hud

  clock, write = reader
  monkeypatch.setattr(hud, 'time', NS(monotonic=lambda: clock[0]))
  sm = hud.RemoteSubMaster([])
  record = {'version': 1, 'sent': 100.0, 'steering_warning': warning}
  write(record)
  sm.update()
  assert sm.steering_warning == warning

  clock[0] += .31
  sm.update()
  assert sm.steering_warning == 0
  write(record, clock[0])
  clock[0] += .03
  sm.update()
  assert sm.steering_warning == warning
  write({'version': 1, 'sent': 100.1}, clock[0])
  clock[0] += .03
  sm.update()
  assert sm.steering_warning == 0


@pytest.mark.parametrize('stamp', [float('nan'), float('inf'), 11., 9.])
def test_replacement_never_reuses_old_valid_cache(reader, stamp):
  clock, write = reader
  write({'version': 1, 'x': 1})
  assert protocol.read_snapshot()
  clock[0] += .021
  write({'version': 1, 'x': 2}, stamp)
  assert protocol.read_snapshot() is None
  clock[0] += .001
  assert protocol.read_snapshot() is None


@pytest.mark.parametrize('bad', [b'bad', b'[]', b'{"version":true}', b'x' * (protocol.MAX_HUD_BYTES + 1)],
                         ids=('bad-json', 'array', 'invalid-version', 'oversized'))
def test_invalid_or_missing_packet_invalidates_cache(reader, bad):
  clock, write = reader
  write({'version': 1})
  assert protocol.read_snapshot()
  protocol.HUD_PACKET.write_bytes(protocol.HEADER.pack(10.) + bad)
  clock[0] += .021
  assert protocol.read_snapshot() is None
  assert protocol.read_snapshot() is None
  write({'version': 1}, clock[0])
  clock[0] += .021
  assert protocol.read_snapshot()
  protocol.HUD_PACKET.unlink()
  clock[0] += .021
  assert protocol.read_snapshot() is None


def test_equal_size_replacement_and_in_place_write_are_detected(reader):
  clock, write = reader
  write({'version': 1, 'x': 1})
  first = protocol.read_snapshot()
  write({'version': 1, 'x': 2})
  clock[0] += .021
  assert protocol.read_snapshot()[1]['x'] == 2
  assert protocol.read_snapshot() is not first
  protocol.HUD_PACKET.write_bytes(protocol.HEADER.pack(clock[0]) + b'{"version": 1, "x": 3}')
  clock[0] += .021
  assert protocol.read_snapshot()[1]['x'] == 3
  clock[0] = 9.
  assert protocol.read_snapshot() is None


def test_immutable_event_bytes_shared_but_replaced_on_content_or_snapshot_change(reader):
  _, write = reader
  def encoded(data):
    return base64.b64encode(data).decode()
  write({'version': 1, 'events': {'carState': encoded(b'first')}})
  value = protocol.read_snapshot()[1]
  a = protocol.snapshot_event_bytes(value, 'carState')
  assert a is protocol.snapshot_event_bytes(value, 'carState') and isinstance(a, bytes)
  value['events']['carState'] = encoded(b'second')
  assert protocol.snapshot_event_bytes(value, 'carState') == b'second'
  assert a == b'first'
  fresh = {'events': {'carState': encoded(b'third')}}
  assert protocol.snapshot_event_bytes(fresh, 'carState') == b'third'
  assert len(protocol._event_bytes) == 1


def test_heatmap_plan_exact_colors_text_incremental_and_expiry():
  cache = HeatmapLabels()
  for name, count, baseline in [('cell_voltages_v', 108, 3.96), ('module_temps_c', 15, 21)]:
    values = [None] * count
    for n in range(count):
      values[n] = baseline + (.02 if name == 'cell_voltages_v' else 1) * (n % 3)
      spread, cells = cache.get(name, values)
      reference = min(v for v in values if v is not None)
      assert spread == max(v for v in values if v is not None) - reference
      for i, (color, ink, number, text) in enumerate(cells):
        value = values[i]
        assert color == heat_color(value, reference, name)
        assert ink == ((16, 22, 28) if value is not None else (220, 220, 225))
        if name == 'cell_voltages_v':
          assert number == f'{i+1:03d}'
          assert text == (f'{value:.2f}' if value is not None else '--')
        else:
          assert text == (f'T{i+1:02d}  {value:.0f}°C' if value is not None else f'T{i+1:02d}  --')
      assert cache.get(name, list(values))[1] is cells
    packet = packet_from_metrics({name: (values, 100.)}, 100.)
    assert panel_from_wire(packet, 60.).value(name)
    expired = panel_from_wire(packet, 60.001).value(name)
    assert expired is None
    assert all(c[0] == (85, 90, 100) and c[-1].endswith('--') for c in cache.get(name, expired)[1])
  assert len(cache._plans) == 2


def test_shared_bytes_never_share_mutable_cereal_builders(monkeypatch):
  from openpilot.cereal import log
  import hud
  event = log.Event.new_message(carState={'vEgo': 12.})
  value = {'sent': 10., 'valid': {'carState': True}, 'alive': {'carState': True},
           'received': {'carState': 10.}, 'mono': {'carState': 100},
           'events': {'carState': base64.b64encode(event.to_bytes()).decode()}}
  monkeypatch.setattr(hud, 'read_snapshot', lambda: (10., value))
  first, second = hud.RemoteSubMaster(['carState']), hud.RemoteSubMaster(['carState'])
  first.update()
  second.update()
  first['carState'].vEgo = 99.
  assert second['carState'].vEgo == 12.
  monkeypatch.setattr(hud, 'read_snapshot', lambda: None)
  second.update()
  assert not second.alive['carState'] and not second.valid['carState']


@pytest.mark.parametrize('value,limit', [(3.9, 20), (3.88, 20), (3.879, 50), (3.84, 100), (2., 2000)])
def test_voltage_profile_keeps_cell_order_median_and_stable_axis(value, limit):
  cells = [3.9] * 108
  cells[1] = cells[107] = value
  profile = cell_voltage_profile(cells)
  assert len(profile.deviations_mv) == 108
  assert profile.deviations_mv[1] == profile.deviations_mv[-1] == pytest.approx((value - 3.9) * 1000)
  assert profile.deviations_mv[0] == profile.deviations_mv[2] == 0
  assert profile.limit_mv == limit
  assert profile.spread_mv == pytest.approx((3.9 - value) * 1000)
  assert profile.lowest_v == value
  assert (profile.lowest_slot, profile.lowest_count) == ((1, 108) if value == 3.9 else (2, 2))
  # The middle two slots of an even-sized sample define the median.
  split = cell_voltage_profile([3.88] * 54 + [3.9] * 54)
  assert split.deviations_mv == (-10.,) * 54 + (10.,) * 54


@pytest.mark.parametrize('bad', [None, True, 1., 4.6, float('nan')])
def test_bad_cell_prevents_full_pack_profile(bad):
  assert cell_voltage_profile([3.9] * 107 + [bad]) is None


def test_cell_voltage_trace_is_batched_cached_and_clears_on_expiry(monkeypatch):
  import cluster_renderer as r

  renderer = r.ClusterUiRenderer(language='en', screen_mode=8)
  rectangles, texts, traces, markers, inputs = [], [], [], [], []
  monkeypatch.setattr(renderer, '_rounded_rect', lambda *args: rectangles.append(args))
  monkeypatch.setattr(renderer, '_draw_text', lambda text, *a, **kw: texts.append((text, a, kw)))
  monkeypatch.setattr(r.rl, 'draw_rectangle', lambda *args: rectangles.append(args))
  monkeypatch.setattr(r.rl, 'draw_line_ex', lambda *args: None)
  def strip(points, count, color):
    assert count == 216
    centers = tuple(((points[i].x + points[i+1].x) / 2, (points[i].y + points[i+1].y) / 2)
                    for i in range(0, count, 2))
    assert points[1].y - points[0].y == 2.5
    traces.append((centers, color))
  monkeypatch.setattr(r.rl, 'draw_triangle_strip', strip)
  monkeypatch.setattr(r.rl, 'draw_circle_v', lambda point, *args: markers.append((point.x, point.y)))
  monkeypatch.setattr(r, 'cell_voltage_profile', lambda values: inputs.append(values) or cell_voltage_profile(values))
  monkeypatch.setattr(renderer, '_ellipsize_text', lambda text, *args: text)
  cells = [3.9] * 108
  cells[-1] = 3.8
  battery = lambda value, elapsed=0.: panel_from_wire(packet_from_metrics(
    {'cell_voltages_v': (list(value), 100.), 'module_temps_c': ([20.] * 15, 100.), 'cell_delta_mv': (31., 100.)}, 100.), elapsed)
  draw = renderer._draw_cell_voltage_profile
  draw(battery(cells), 1148, 1892, 286)
  assert len(traces) == 1 and len(traces[0][0]) == 108
  assert traces[0][0][0] == (1215., 364.5)
  assert traces[0][0][-1] == markers[-1] == (1884., 420.)
  assert ('Min #108 3.800 V / Max-min 100 mV', (1892, 286, 18, renderer._current_theme().text),
          {'anchor': 'right'}) in texts
  assert {'+100', '-100', '1', '27', '54', '81', '108'} <= {t[0] for t in texts}

  chart = renderer._cell_voltage_chart
  for _ in range(20):
    draw(battery(cells), 1148, 1892, 286)
    assert renderer._cell_voltage_chart is chart
  assert len(inputs) == 1 and len(traces) == 21

  for layout in (0, 1):
    renderer.set_panel_layout(layout)
    texts.clear()
    rectangles.clear()
    renderer._draw_charging_detail(NS(battery=battery(cells)))
    assert len(inputs) == 1
    assert len([rect for rect in rectangles if len(rect) == 5]) == 15
    assert traces[-1][0][0][0] == renderer._driving_panel_offset_design_x() + 91
    assert traces[-1][0][-1][0] == renderer._driving_panel_offset_design_x() + r.CAMERA_BACKGROUND_W - 32
    assert texts.count(next(t for t in texts if 'median' in t[0])) == 1

  texts.clear()
  count = len(traces)
  draw(battery(cells, 60.001), 1148, 1892, 286)
  draw(battery([*cells[:-1], None]), 1148, 1892, 286)
  assert len(traces) == count
  assert {t[0] for t in texts} >= {'Min -- / Max-min -- mV', 'Waiting for all 108 cell voltages'}
  assert renderer._cell_voltage_chart[-2:] == (None, None)
  draw(battery([3.9] * 108), 1148, 1892, 286)
  assert len(traces) == count + 1 and traces[-1][0][-1][1] == 364.5
  texts.clear()
  renderer._draw_battery_panel(NS(battery=battery(cells)))
  assert not any('BMS' in t[0] for t in texts)
  texts.clear()
  renderer._draw_battery_panel(NS(battery=battery([None] * 108)))
  assert 'Min -- / Max-min -- mV · BMS 31 mV' in {t[0] for t in texts}


@pytest.mark.parametrize('language,title,axis,missing', [
  ('en', 'Trip battery SOC (%)', 'Elapsed trip (min:sec)', 'Waiting for trip SOC'),
  ('ko', '주행 중 배터리 잔량 (%)', '주행 경과 (분:초)', '배터리 잔량 기록 수신 대기'),
])
def test_driving_soc_trace_uses_elapsed_time_reuses_mesh_and_breaks_gaps(monkeypatch, language, title, axis, missing):
  import cluster_renderer as r

  renderer = r.ClusterUiRenderer(language=language, screen_mode=8)
  samples = ((0., 76.), (60., 75.), (120., None), (180., 74.), (240., 72.))
  state = NS(battery=None, trip_report=NS(soc_history=samples, soc_elapsed_s=240.))
  traces, texts = [], []
  monkeypatch.setattr(renderer, '_rounded_rect', lambda *args: None)
  monkeypatch.setattr(renderer, '_draw_text', lambda text, *args, **kwargs: texts.append((text, args)))
  monkeypatch.setattr(renderer, '_ellipsize_text', lambda text, *args: text)
  monkeypatch.setattr(r.rl, 'draw_line_ex', lambda *args: None)
  monkeypatch.setattr(r.rl, 'draw_triangle_strip',
                      lambda points, count, color: traces.append(tuple((p.x, p.y) for p in points[0:count])))

  renderer._draw_battery_panel(state)
  # Two two-point strips joined by degenerate triangles that cannot fill the gap.
  trace, = traces
  assert len(trace) == 10 and trace[3] == trace[4] and trace[5] == trace[6]
  left = renderer._information_panel_x(r.NAVI_LIVE_PANEL_X) + 91
  right = renderer._information_panel_x(r.NAVI_LIVE_PANEL_X) + r.NAVI_LIVE_PANEL_W - 56
  centers = [(sum(p[0] for p in trace[i:i + 2]) / 2, sum(p[1] for p in trace[i:i + 2]) / 2)
             for i in (0, 2, 6, 8)]
  assert [x for x, _ in centers] == pytest.approx([left, left + (right - left) / 4, right - (right - left) / 4, right])
  assert [y for _, y in centers] == pytest.approx([347.8, 357.5, 367.2, 386.6])
  assert {title, axis, '0:00', '1:00', '2:00', '3:00', '4:00', '70%', '75%', '80%'} <= {t for t, _ in texts}
  assert not any('108-cell' in t or '108셀' in t or t == missing for t, _ in texts)

  cached = renderer._trip_soc_plot_cache
  renderer._draw_battery_panel(state)
  assert renderer._trip_soc_plot_cache is cached and traces[-1] == trace
  renderer.set_panel_layout(1)
  renderer._draw_battery_panel(state)
  assert renderer._trip_soc_plot_cache is not cached and traces[-1][0][0] < trace[0][0]

  texts.clear()
  state.trip_report = NS(soc_history=((20., None),), soc_elapsed_s=20.)
  renderer._draw_battery_panel(state)
  assert {title, missing, '0:20'} <= {t for t, _ in texts}
  assert renderer._trip_soc_plot_cache[-1] is None and len(traces) == 3


def test_module_profile_preserves_half_degrees_and_first_hottest_sensor():
  temperatures = [15.5] * 15
  temperatures[6] = temperatures[11] = 17.5
  profile = module_temperature_profile(temperatures)
  assert (profile.median_c, profile.hottest_slot, profile.hottest_c) == (15.5, 7, 17.5)
  assert module_temperature_profile([None] + temperatures[1:]) is None
  assert module_temperature_profile(temperatures[:-1]) is None
  _, tiles = HeatmapLabels().get('module_temps_c', temperatures)
  assert [tiles[i][-1] for i in (0, 6, 11)] == ['T01  15.5°C', 'T07  17.5°C', 'T12  17.5°C']
