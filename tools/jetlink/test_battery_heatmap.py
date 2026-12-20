"""Synthetic sensor data: protocol/indices/freshness, not PV5 calibration."""
from dataclasses import replace
import json
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'tools/jetlink'), str(ROOT / 'openpilot/selfdrive/carrot/cluster')]

from cluster_battery import (charging_view, heat_color, packet_from_metrics,
                             panel_from_wire, valid_value)


def test_arrays_are_bounded_immutable_expire_and_unknowns_stay_grey():
  raw = [3.88] * 108
  metrics = {'cell_voltages_v': (raw, 100.), 'module_temps_c': ([0.] * 15, 100.)}
  packet = packet_from_metrics(metrics, 101)
  panel = panel_from_wire(json.loads(json.dumps(packet)))
  assert isinstance(panel.value('cell_voltages_v'), tuple)
  raw[0] = 3.0
  assert panel.value('cell_voltages_v')[0] == 3.88
  assert panel_from_wire(packet, 59.01).value('cell_voltages_v') is None
  for invalid in ([3.88] * 109, [3.88] * 107, [None] * 108, [float('nan')] * 108,
                  [True] * 108, [[3.88]] * 108, [0.] * 108):
    assert not valid_value('cell_voltages_v', invalid)
  assert valid_value('module_temps_c', [0.] * 15)
  assert heat_color(None, 3.88, 'cell_voltages_v') == (85, 90, 100)
  assert heat_color(3.88, 3.88, 'cell_voltages_v') == (55, 205, 115)
  assert heat_color(4., 3.88, 'cell_voltages_v') == (240, 65, 65)
  # Fixed scale: a small spread is not normalized to red in every frame.
  assert heat_color(3.89, 3.88, 'cell_voltages_v') != heat_color(3.88, 3.88, 'cell_voltages_v')
  assert heat_color(3.89, 3.88, 'cell_voltages_v') != (240, 65, 65)
  assert heat_color(29, 21, 'module_temps_c') == (240, 65, 65)


@pytest.mark.parametrize('gear,speed,fresh,expected', [
  ('P', 0., True, True), ('D', 0., True, False), ('P', 1., True, False),
  ('P', 0., False, False), ('P', float('nan'), True, False), ('P', -1., True, False),
])
def test_detail_view_requires_fresh_park_not_charging(gear, speed, fresh, expected):
  for metrics in ({'charge_mode': ('dc', 100.)}, {'charge_mode': ('ac', 100.)},
                  {'charge_mode': ('off', 100.)}, {'pack_power_kw': (-10., 100.)}, {}):
    data = panel_from_wire(packet_from_metrics(metrics, 100.))
    assert charging_view(data, gear, speed, fresh) == expected
  assert not charging_view(None, gear, speed, fresh)



@pytest.mark.parametrize('pending', [None, 'charge_mode', [['charge_mode']], ['unknown']])
def test_bad_wire_provenance_fails_closed(pending):
  assert not panel_from_wire({'version': 1, 'fields': {'charge_mode': {'value': 'ac', 'age_s': 0.}},
                              'unverified_fields': pending}).fields


def test_health_renderer_reverts_on_stale_motion_or_gear_change_not_charge_end(monkeypatch):
  import hud_health as h
  import hud_protocol
  from cluster_live import standby_state
  clock = [10.1]
  metrics = {'charge_mode': ('ac', 100.), 'pack_power_kw': (-5., 100.)}
  record = {'sent': 100., 'battery_hud': packet_from_metrics(metrics, 100.),
            'received': {'carState': 99.95}, 'events': {'carState': 'present'},
            'alive': {'carState': True}, 'valid': {'carState': True}}
  monkeypatch.setattr(hud_protocol, 'read_snapshot', lambda: (10., record))
  monkeypatch.setattr(h.time, 'monotonic', lambda: clock[0])
  monkeypatch.setattr(h, '_fresh', lambda *args: {})
  ui = h.HealthRenderer(screen_mode=8)
  monkeypatch.setattr(h.ClusterUiRenderer, 'render', lambda *args: None)
  parked = replace(standby_state(), gear_text='P', speed_kph=0.)
  ui.render(parked)
  assert ui._charging_dashboard_active
  ui.render(replace(parked, gear_text='D'))
  assert not ui._charging_dashboard_active
  ui.render(replace(parked, speed_kph=3.))
  assert not ui._charging_dashboard_active
  clock[0] = 10.4
  ui.render(parked)
  assert not ui._charging_dashboard_active  # Battery data is still fresh.
  clock[0] = 10.1
  record['battery_hud'] = packet_from_metrics({'charge_mode': ('off', 100.), 'pack_power_kw': (-5.,100.)},100.)
  ui.render(parked)
  assert ui._charging_dashboard_active  # P selects detail; charge end does not hide it.
  ui.render(replace(parked, gear_text='D'))
  assert not ui._charging_dashboard_active  # Negative power cannot select it in D.
  record['battery_hud'] = packet_from_metrics({}, 100.)
  ui.render(parked)
  assert ui._charging_dashboard_active  # Missing battery values remain gray in P.
  ui.screen_mode = 0
  ui.render(parked)
  assert not ui._charging_dashboard_active  # Other screen modes stay unchanged.
  assert not h.vehicle_motion_fresh(None, 10.)
  record['sent'] = 99.
  assert not h.vehicle_motion_fresh((10.,record), 10.1)  # Future-dated motion is rejected.


@pytest.mark.parametrize('mode,title', [('dc', 'DC CHARGING'), ('ac', 'AC CHARGING'),
                                       ('off', 'STATIONARY BATTERY OVERVIEW'), (None, 'STATIONARY BATTERY OVERVIEW')])
def test_charging_layout_draws_one_voltage_profile_and_15_temperature_slots_without_world(monkeypatch, mode, title):
  import cluster_renderer as r
  from cluster_live import standby_state
  renderer = r.ClusterUiRenderer()
  renderer._charging_dashboard_active = True
  arrays = {'cell_voltages_v': ([3.88] * 107 + [None], 100.), 'module_temps_c': ([20] * 15, 100.),
            **({'charge_mode': (mode, 100.)} if mode else {})}
  renderer.language = 'en'
  state = replace(standby_state(), battery=panel_from_wire(packet_from_metrics(arrays, 100.)))
  rectangles, texts = [], []
  monkeypatch.setattr(r.rl, 'draw_rectangle', lambda *args: rectangles.append(args))
  monkeypatch.setattr(r.rl, 'draw_line_ex', lambda *args: None)
  monkeypatch.setattr(r.rl, 'draw_triangle_strip', lambda *args: pytest.fail('partial array must not draw a trace'))
  monkeypatch.setattr(renderer, '_rounded_rect', lambda *args: None)
  monkeypatch.setattr(renderer, '_draw_text', lambda text, *args, **kwargs: texts.append(str(text)))
  monkeypatch.setattr(renderer, '_ellipsize_text', lambda text, *args: text)
  renderer._draw_charging_detail(state)
  assert len(rectangles) == 15
  assert texts.count('108-cell voltage vs. median (mV)') == 1
  assert 'Waiting for all 108 cell voltages' in texts and 'Min -- / Max-min -- mV' in texts
  assert title in texts
  texts.clear()
  renderer._draw_battery_panel(state)
  assert '108-cell voltage vs. median (mV)' not in texts
  calls = []
  monkeypatch.setattr(renderer, '_clear_world', lambda: calls.append('clear'))
  monkeypatch.setattr(renderer, '_render_world', lambda *args: pytest.fail('charging must skip 3D'))
  monkeypatch.setattr(renderer, '_draw_battery_panel', lambda *args: calls.append('battery'))
  monkeypatch.setattr(renderer, '_draw_charging_detail', lambda *args: calls.append('details'))
  monkeypatch.setattr(renderer, '_draw_status_footer', lambda *args: calls.append('footer'))
  monkeypatch.setattr(renderer, '_draw_alert_overlay', lambda *args: calls.append('alerts'))
  monkeypatch.setattr(r.rl, 'rl_push_matrix', lambda: None)
  monkeypatch.setattr(r.rl, 'rl_pop_matrix', lambda: None)
  monkeypatch.setattr(r.rl, 'rl_scalef', lambda *args: None)
  renderer.render(state, (False, False))
  assert calls == ['clear', 'battery', 'details', 'footer', 'alerts']
