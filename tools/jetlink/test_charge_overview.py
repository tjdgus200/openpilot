"""Synthetic charge data for the Screen 8 display and routing tests."""
from dataclasses import replace
from pathlib import Path
import sys

import pytest

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).resolve().parents[2] / 'openpilot/selfdrive/carrot/cluster')]
from cluster_battery import BatteryPanelData, ChargeHistory, ChargeSample, PV5_CAN_REGEN_LIMIT_FIELD
from cluster_live import standby_state
import cluster_renderer as r


def history(park_confirmed=True):
  sample = ChargeSample(300., 58.2, 18.5, 20., 21.5) if park_confirmed else ChargeSample(300., None, None, None, None)
  return ChargeHistory(300., sample, (sample,), observed_energy_kwh=4.25, peak_input_kw=63.2, park_confirmed=park_confirmed)


@pytest.mark.parametrize("language,layout", [
  ('en', r.CLUSTER_PANEL_LAYOUT_DRIVING_LEFT),
  ('ko', r.CLUSTER_PANEL_LAYOUT_DRIVING_RIGHT),
])
def test_charging_summary_uses_fresh_signals_and_current_graph_spread(monkeypatch, language, layout):
  ui = r.ClusterUiRenderer(language=language, screen_mode=8, panel_layout=layout)
  data = BatteryPanelData(
    fields=(('can_soc_2fa_percent', 49., .05), ('can_soc_235_percent', 51.1, .06),
            ('max_temp_c', 68., .25), ('min_temp_c', 60., .25), ('coolant_inlet_c', 4., .25),
            ('cell_delta_mv', 99., .25), ('soc_percent', 76., .25), ('can_pack_power_kw', -58.234, .1),
            ('compressor_rpm_est', 4007, .02), ('pack_heater_kw_est', 0., .1)),
    can_cell_voltages_v=(3.901,) * 107 + (3.94,),
  )
  state = replace(standby_state(), battery=data)
  texts = {}
  monkeypatch.setattr(ui, '_rounded_rect', lambda *args: None)
  monkeypatch.setattr(ui, '_draw_text', lambda text, x, y, size, *args, **kwargs: texts.update({text: (x, y, size)}))
  monkeypatch.setattr(r.rl, 'draw_line_ex', lambda *args: None)

  ui._draw_charge_overview(state, history())
  labels = (('충전 요약', '관측 충전량', '최대 유입 전력', '배터리 잔량', '전력 사용량', '팩 온도차 (15센서)', '셀 전압차 (108셀)')
            if language == 'ko' else
            ('Charging summary', 'Observed energy', 'Peak input power', 'Battery SOC', 'Pack power usage',
             'Pack temperature spread', 'Cell voltage spread (108 cells)'))
  assert set(labels).issubset(texts)
  assert {'4.25 kWh', '63.20 kW', '-58.23 kW', '51.1%', '3°C', '39 mV'}.issubset(texts)
  assert not {'58.2 kW', '68°C', '60°C', '21.5°C', '18.5°C', '4°C', '99 mV', '76%', '49%'}.intersection(texts)
  panel_x = ui._information_panel_x(r.NAVI_LIVE_PANEL_X)
  components = {'컴프레서 원시값', '팩 히터'} if language == 'ko' else {'Raw compressor', 'Pack heater'}
  thermal = components | {'4007', '0.0 kW'}
  assert thermal <= texts.keys()
  assert not any('rpm' in text.lower() for text in texts)
  for text, (x, y, size) in texts.items():
    assert panel_x <= x < panel_x + r.NAVI_LIVE_PANEL_W
    if text in thermal:
      assert y == 445
      assert 430 < y - size / 2 <= y + size / 2 <= r.DESIGN_HEIGHT - 20
    else:
      assert 76 <= y - size / 2 <= y + size / 2 <= 430

  texts.clear()
  ui._draw_charge_overview(state, history(park_confirmed=False))
  assert {'4.25 kWh', '63.20 kW', '-- kW', '--%', '--°C', '-- mV'}.issubset(texts)
  assert not {'49%', '51.1%', '-58.23 kW', '3°C', '39 mV'}.intersection(texts)

  texts.clear()
  history_without_inputs = replace(history(), observed_energy_kwh=None, peak_input_kw=None)
  ui._draw_charge_overview(replace(state, battery=None), history_without_inputs)
  assert {'-- kWh', '-- kW', '--', '--%', '-- mV', '3°C'}.issubset(texts)
  assert not {'4007', '0.0 kW'}.intersection(texts)


@pytest.mark.parametrize("active,session,expected", [
  (True, True, ['clear', 'history', 'summary', 'footer', 'alert']),
  (True, False, ['clear', 'ordinary', 'details', 'footer', 'usage', 'alert']),
  (False, False, ['world', 'driving', 'ordinary', 'footer', 'usage', 'alert']),
])
def test_screen8_renders_summary_only_with_active_charge_history(monkeypatch, active, session, expected):
  ui = r.ClusterUiRenderer(language='en', screen_mode=8)
  ui._charging_dashboard_active = active
  state = replace(standby_state(), charging_history=history() if session else None)
  calls = []
  for method, item in (
    ('_clear_world', 'clear'), ('_render_world', 'world'), ('_draw_driving_hud_content', 'driving'),
    ('_draw_charging_history', 'history'), ('_draw_charge_overview', 'summary'), ('_draw_battery_panel', 'ordinary'),
    ('_draw_charging_detail', 'details'), ('_draw_git_status', 'footer'), ('_draw_alert_overlay', 'alert'),
  ):
    monkeypatch.setattr(ui, method, lambda *args, item=item: calls.append(item))
  monkeypatch.setattr(ui, '_draw_cluster_core_usage', lambda *args, **kwargs: calls.append('usage'))
  for function in ('rl_push_matrix', 'rl_pop_matrix', 'rl_scalef', 'rl_translatef'):
    monkeypatch.setattr(r.rl, function, lambda *args: None)

  ui.render(state, (False, False))
  assert calls == expected


@pytest.mark.parametrize('language,label', [('en', 'Regen limit'), ('ko', '회생 한도')])
@pytest.mark.parametrize('limit,expected', [(72.85, '72.85'), (655.34, '655.34'), (0., '0'), (None, '--')])
@pytest.mark.parametrize('power,shown', [(-58.234, '-58.23'), (136.58, '136.58'), (0., '0'), (None, '--')])
@pytest.mark.parametrize('layout', [r.CLUSTER_PANEL_LAYOUT_DRIVING_LEFT, r.CLUSTER_PANEL_LAYOUT_DRIVING_RIGHT])
def test_pv5_stationary_and_charging_put_regen_limit_above_pack_power(
    monkeypatch, language, label, limit, expected, power, shown, layout,
):
  ui = r.ClusterUiRenderer(language=language, screen_mode=8, panel_layout=layout)
  fields = tuple((name, value, .1) for name, value in
                 (('can_pack_power_kw', power), (PV5_CAN_REGEN_LIMIT_FIELD, limit)) if value is not None)
  state = replace(standby_state(), battery=BatteryPanelData(fields=fields), gear_text='P', is_real_pv5=True)
  texts = {}
  lines = []
  monkeypatch.setattr(ui, '_rounded_rect', lambda *args: None)
  monkeypatch.setattr(ui, '_draw_text',
                      lambda text, x, y, size, color, anchor='left': texts.setdefault(text, []).append((x, y, size, anchor)))
  monkeypatch.setattr(ui, '_measure_text', lambda text, size, *args: (len(text) * size * .6, size))
  monkeypatch.setattr(ui, '_draw_trip_soc_chart', lambda *_: None)
  monkeypatch.setattr(r.rl, 'draw_line_ex', lambda start, end, *_: lines.append((start.x, start.y, end.x, end.y)))
  limit_text = f'{label} {expected} kW'
  power_text = f'{shown} kW'

  ui._draw_battery_panel(state)
  assert limit_text not in texts
  ui._charging_dashboard_active = True
  for draw, power_size in (
    (lambda: ui._draw_battery_panel(state), 26),
    (lambda: ui._draw_charge_overview(state, history()), 31),
  ):
    texts.clear()
    lines.clear()
    draw()
    ceiling, = texts[limit_text]
    actual, = (entry for entry in texts[power_text] if entry[2:] == (power_size, 'right'))
    assert ceiling[0] == actual[0]
    assert ceiling[2:] == (17, 'right')
    assert ceiling[1] + ceiling[2] / 2 < actual[1] - actual[2] / 2
    bottom = actual[1] + actual[2] / 2
    top = ceiling[1] - ceiling[2] / 2
    assert all(not (x1 < actual[0] <= x2 and top <= y1 == y2 <= bottom) for x1, y1, x2, y2 in lines)


@pytest.mark.parametrize('mode,y', [('charge', 445), ('park', 327), ('drive', 261)])
def test_pv5_climate_row_includes_only_compressor_and_cabin_ptc_in_total(monkeypatch, mode, y):
  ui = r.ClusterUiRenderer(language='ko', screen_mode=8)
  ui._charging_dashboard_active = mode != 'drive'
  ui._offroad_park_display = mode == 'park'
  fields = (('compressor_kw_est', .28, .1), ('cabin_ptc_kw_est', .22, .1), ('pack_heater_kw_est', 2., .1))
  state = replace(standby_state(), battery=BatteryPanelData(fields=fields), gear_text='D' if mode == 'drive' else 'P',
                  is_real_pv5=mode != 'park', onroad=mode != 'park')
  row = []
  monkeypatch.setattr(ui, '_rounded_rect', lambda *args: None)
  monkeypatch.setattr(ui, '_draw_text', lambda text, x, cy, *args, **kwargs: row.append(text) if cy == y else None)
  monkeypatch.setattr(ui, '_measure_text', lambda text, size, *args: (len(text) * size * .6, size))
  monkeypatch.setattr(ui, '_draw_trip_soc_chart', lambda *_: None)
  monkeypatch.setattr(r.rl, 'draw_line_ex', lambda *_: None)
  if mode == 'charge':
    ui._draw_charge_overview(state, history())
  else:
    ui._draw_battery_panel(state)
  assert row == ['공조 합계 추정', '0.50 kW', '압축기', '0.28 kW', 'PTC', '0.22 kW', '팩 히터', '2.0 kW']
  if mode == 'charge':
    row.clear()
    ui._draw_charge_overview(state, history(False))
    assert row[1::2] == ['-- kW'] * 4
