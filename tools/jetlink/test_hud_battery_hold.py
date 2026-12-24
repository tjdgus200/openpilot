from dataclasses import replace
from pathlib import Path
import sys

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).resolve().parents[2] / 'openpilot/selfdrive/carrot/cluster')]
from cluster_battery import DRIVE_TEMP_FIELD, packet_from_metrics, remote_panel
from hud_health import CanBatteryDisplayHold


def packet(received, values=None):
  return received, {'sent': received, 'battery_hud': packet_from_metrics(values or {}, received)}


def panel(snap):
  return remote_panel(snap, snap[0])


def test_missing_drivetrain_reading_is_not_held_with_coolant():
  hold = CanBatteryDisplayHold()
  snap = packet(10., {DRIVE_TEMP_FIELD: (35., 10.), 'coolant_temp_b_c': (22., 10.)})
  assert hold.update(panel(snap), snap, 10.).value(DRIVE_TEMP_FIELD) == 35.
  snap = packet(10.05)
  shown = hold.update(panel(snap), snap, 10.05)
  assert shown.value(DRIVE_TEMP_FIELD) is None
  assert shown.value('coolant_temp_b_c') == 22.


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


def test_slow_can_soc_regen_and_complete_sweeps_hold_2p5s_from_original_sample():
  hold = CanBatteryDisplayHold()
  values = {
    'can_soc_235_percent': (64., 80.),
    'can_regen_limit_kw': (42.5, 80.),
    'module_temps_c': ([18.] * 14 + [27.], 80.),
    'max_temp_c': (27., 80.), 'min_temp_c': (18., 80.),
    'cell_voltages_v': ([3.70] * 107 + [3.72], 80.), 'cell_delta_mv': (20., 80.),
  }
  # Samples are 0.2 s older than this receiver packet; leases start at sample time.
  snap = packet(80.2, values)
  for item in snap[1]['battery_hud']['fields'].values():
    item['source'] = 'can'
  shown = hold.update(panel(snap), snap, 80.2)
  assert shown.value('can_soc_235_percent') == 64.
  assert shown.value('can_regen_limit_kw') == 42.5
  assert shown.value('cell_delta_mv') == 20.
  assert shown.value('module_temps_c')[-1] == 27.
  # Empty packets arrive at 10 Hz. A high packet rate must not shorten
  # the hold, which starts at measurement time.
  for i in range(1, 24):
    snap = packet(80. + (2 + i) * .1)
    shown = hold.update(panel(snap), snap, snap[0])
    assert shown.value('can_soc_235_percent') == 64.
    assert shown.value('can_regen_limit_kw') == 42.5
    assert shown.value('cell_delta_mv') == 20.
    assert shown.value('module_temps_c')[-1] == 27.
    assert shown.can_module_temps_c is None and shown.can_cell_voltages_v is None
    assert len(shown.value('cell_voltages_v')) == 108
  snap = packet(82.51)
  shown = hold.update(panel(snap), snap, snap[0])
  assert shown.value('can_soc_235_percent') is None
  assert shown.value('can_regen_limit_kw') is None
  assert shown.value('cell_delta_mv') is None
  assert shown.value('module_temps_c') is None


def test_power_hold_is_half_second_from_original_sample_despite_live_10hz_stream():
  hold = CanBatteryDisplayHold()
  # The CAN sample predates its containing packet by 0.1 s.
  snap = packet(90., {'can_pack_power_kw': (18., 89.9)})
  assert hold.update(panel(snap), snap, 90.).value('can_pack_power_kw') == 18.
  for i in range(1, 5):
    snap = packet(90. + i * .1)
    shown = hold.update(panel(snap), snap, snap[0])
    assert shown.value('can_pack_power_kw') == 18.
  snap = packet(90.41)
  assert hold.update(panel(snap), snap, snap[0]).value('can_pack_power_kw') is None


def test_present_expired_slow_soc_sample_clears_cache_immediately():
  hold = CanBatteryDisplayHold()
  snap = packet(100., {'can_soc_235_percent': (55., 100.)})
  assert hold.update(panel(snap), snap, 100.).value('can_soc_235_percent') == 55.
  expired = packet(100.1, {'can_soc_235_percent': (55., 100.)})
  expired[1]['battery_hud']['can_estimates']['can_soc_235_percent']['age_s'] = .501
  assert panel(expired).value('can_soc_235_percent') is None
  assert hold.update(panel(expired), expired, 100.1).value('can_soc_235_percent') is None


def test_missing_climate_component_is_not_held_or_summed_across_packets():
  hold = CanBatteryDisplayHold()
  snap = packet(12., {'compressor_kw_est': (.28, 12.), 'cabin_ptc_kw_est': (.22, 12.)})
  assert hold.update(panel(snap), snap, 12.).climate_power_kw() == (.28, .22, .50)
  snap = packet(12.1, {'compressor_kw_est': (0., 12.1)})
  assert hold.update(panel(snap), snap, 12.1).climate_power_kw() == (0., None, None)
  snap = packet(12.2)
  assert hold.update(panel(snap), snap, 12.2).climate_power_kw() == (None, None, None)
