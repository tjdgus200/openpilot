from dataclasses import replace
from pathlib import Path
import sys

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).resolve().parents[2] / 'openpilot/selfdrive/carrot/cluster')]
from cluster_battery import packet_from_metrics, remote_panel
from hud_health import CanBatteryDisplayHold


def packet(received, values=None):
  return received, {'sent': received, 'battery_hud': packet_from_metrics(values or {}, received)}


def panel(snap):
  return remote_panel(snap, snap[0])


def test_five_absent_packets_held_and_sixth_clears():
  hold = CanBatteryDisplayHold()
  snap = packet(10.0, {'can_pack_power_kw': (0.0, 10.0)})
  assert hold.update(panel(snap), snap, 10.0).value('can_pack_power_kw') == 0.0
  for count in range(1, 6):
    snap = packet(10.0 + count * .05)
    shown = hold.update(panel(snap), snap, snap[0])
    assert shown.value('can_pack_power_kw') == 0.0
    if count == 5:
      assert shown.status == 'held'
  snap = packet(10.30)
  assert hold.update(panel(snap), snap, snap[0]).value('can_pack_power_kw') is None


def test_duplicate_redraw_does_not_consume_packet_budget_or_refresh_age():
  hold = CanBatteryDisplayHold()
  snap = packet(20.0, {'can_pack_power_kw': (42.0, 20.0)})
  hold.update(panel(snap), snap, 20.0)
  missing = packet(20.1)
  first = hold.update(panel(missing), missing, 20.1)
  redraw = hold.update(panel(missing), missing, 20.4)
  first_age = next(age for name, _, age in first.fields if name == 'can_pack_power_kw')
  redraw_age = next(age for name, _, age in redraw.fields if name == 'can_pack_power_kw')
  assert first.value('can_pack_power_kw') == redraw.value('can_pack_power_kw') == 42.0
  assert redraw_age > first_age
  snap = packet(20.2)
  assert hold.update(panel(snap), snap, 20.61).value('can_pack_power_kw') is None


def test_present_but_expired_field_clears_cache():
  hold = CanBatteryDisplayHold()
  snap = packet(30.0, {'can_pack_power_kw': (21.0, 30.0)})
  hold.update(panel(snap), snap, 30.0)
  expired = packet(30.1, {'can_pack_power_kw': (21.0, 30.)})
  expired[1]['battery_hud']['can_estimates']['can_pack_power_kw']['age_s'] = .501
  assert panel(expired).value('can_pack_power_kw') is None
  assert hold.update(panel(expired), expired, 30.1).value('can_pack_power_kw') is None


def test_field_independence_fresh_zero_and_fresh_obd_status():
  hold = CanBatteryDisplayHold()
  snap = packet(40.0, {'can_pack_power_kw': (12.0, 40.0), 'can_soc_235_percent': (80.0, 40.0)})
  hold.update(panel(snap), snap, 40.0)
  snap = packet(40.1, {'can_soc_235_percent': (0.0, 40.1)})
  live = panel(snap)
  live = replace(live, fields=live.fields + (('soc_percent', 71.0, 0.0),))
  shown = hold.update(live, snap, 40.1)
  assert shown.value('can_soc_235_percent') == 0.0
  assert shown.value('can_pack_power_kw') == 12.0
  assert shown.status == 'receiving'


def test_no_initial_value_is_not_invented_and_unmodified_panel_is_same_object():
  hold = CanBatteryDisplayHold()
  snap = packet(50.0)
  empty = panel(snap)
  assert hold.update(empty, snap, 50.0) is empty


def test_complete_can_sweeps_are_held_only_for_the_painter(monkeypatch):
  from cluster_battery import ChargeHistory, ChargeSample
  from cluster_live import standby_state
  import hud_health as hud

  ui = hud.HealthRenderer(language='en', screen_mode=8)
  ui._offroad_park_display = False
  ui._vehicle_data_current = False
  state = replace(standby_state(), is_real_pv5=True, onroad=True)
  values = {'module_temps_c': [14.] * 14 + [23.], 'max_temp_c': 23., 'min_temp_c': 14.,
            'cell_voltages_v': [3.71] * 107 + [3.72], 'cell_delta_mv': 10., 'coolant_inlet_c': 23.}
  snap = packet(60., {key: (value, 60.) for key, value in values.items()})
  for item in snap[1]['battery_hud']['fields'].values():
    item['source'] = 'can'
  ui._can_readouts(state, panel(snap), snap, 60., False)
  empty = packet(60.1)
  shown = ui._can_readouts(state, panel(empty), empty, 60.1, False)
  assert shown.value('cell_delta_mv') == 10. and shown.value('coolant_inlet_c') == 23.
  assert shown.can_module_temps_c is shown.can_module_temps_sampled_at is shown.can_cell_voltages_v is None
  texts = []
  ui._draw_text = lambda text, *a, **kw: texts.append(text)
  ui._rounded_rect = lambda *a: None
  ui._ellipsize_text = lambda text, *a: text
  ui._measure_text = lambda text, size: (100., size)
  monkeypatch.setattr(hud.rl, 'draw_line_ex', lambda *a: None)
  ui._draw_battery_panel(replace(state, battery=shown))
  assert '23°C' in texts and '14°C' in texts
  assert not any('waiting' in s.lower() and 'battery data' in s.lower() for s in texts)
  history = ChargeHistory(1., ChargeSample(1., None, None, None, None), ())
  texts.clear()
  ui._draw_charge_overview(replace(state, battery=shown), history)
  assert '10 mV' in texts and '9°C' in texts and history.current.temp_min_c is None
  texts.clear()
  ui._draw_charge_overview(replace(state, battery=shown), replace(history, park_confirmed=False))
  assert '10 mV' not in texts and '9°C' not in texts
  partial = packet(60.2, {'max_temp_c': (51., 60.2)})
  shown = ui._can_readouts(state, panel(partial), partial, 60.2, False)
  assert shown.value('max_temp_c') == 51. and shown.value('min_temp_c') is None
  assert ui._held_temps is None and ui._held_cells is not None
  ui.set_screen_mode(7)
  assert not ui._can_readouts(state, panel(empty), empty, 60.3, False).fields


def test_expiry_on_repeated_frame_must_not_be_replaced_by_the_cache():
  hold = CanBatteryDisplayHold()
  snap = packet(71., {'can_pack_power_kw': (5., 70.6)})
  assert hold.update(panel(snap), snap, 71.).value('can_pack_power_kw') == 5.
  assert not hold.update(remote_panel(snap, 71.2), snap, 71.2).fields
  assert not hold.update(panel(packet(71.3)), packet(71.3), 71.3).fields
