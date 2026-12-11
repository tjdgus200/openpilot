import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).resolve().parents[2] / 'openpilot/selfdrive/carrot/cluster')]
from cluster_battery import CHARGE_HISTORY_LIMIT, ChargeSession, packet_from_metrics, remote_panel


TEMPS = tuple(range(15, 30))


def wire(now, power=-5.6, temp_stamp=None, parked=True):
  metrics = {}
  if power is not None:
    metrics['can_pack_power_kw'] = power, now
  if temp_stamp is not None:
    metrics['module_temps_c'] = TEMPS, temp_stamp
  packet = packet_from_metrics(metrics, now)
  if temp_stamp is not None:
    packet['fields']['module_temps_c']['source'] = 'can'
  if parked is not None:
    packet['parked'] = parked
  return packet


def snapshot(now, power=-5.6, temp_stamp=None, parked=True):
  return now, dict(sent=now, received={'carState': now}, events={'carState': 'fixture'},
                   alive={'carState': True}, valid={'carState': True}, mono={'carState': round(now * 1e9) - 1},
                   battery_hud=wire(now, power, temp_stamp, parked))


def sample(tracker, now, power=-5.6, temp_stamp=None, parked=True):
  return tracker.update(remote_panel(snapshot(now, power, temp_stamp, parked), now), parked, now)


def start(tracker):
  for step in range(12):
    assert sample(tracker, 100 + step * .25) is None
  result = sample(tracker, 103.)
  assert result.current.power_kw == 5.6
  assert result.samples[0].elapsed_s == 0.
  assert result.elapsed_s == 3.
  return result


def test_charging_requires_continuous_pack_input_and_fresh_park():
  tracker = ChargeSession()
  for step in range(16):
    now = 94 + step * .25
    metrics = dict(pack_power_kw=(-50., now), max_temp_c=(42., now))
    ordinary = packet_from_metrics(metrics, now)
    _, record = snapshot(now)
    record['battery_hud'] = ordinary
    assert tracker.update(remote_panel((now, record), now), True, now) is None
  for step in range(8):
    now = 98 + step * .25
    assert sample(tracker, now, power=-.9) is None
  start(tracker)
  assert sample(tracker, 103.25, power=-140., parked=False) is None
  for step in range(12):
    assert sample(tracker, 104 + step * .25, power=-140., parked=False) is None
  assert sample(tracker, 107., power=-140.) is None


def test_preserves_session_during_short_gaps_separating_measured_zero():
  tracker = ChargeSession()
  start(tracker)
  for step in range(1, 5):
    zero = sample(tracker, 103 + step * .25, power=2.)
  assert zero.current.power_kw == 0.0
  assert zero.current.begins_segment is False
  missing = sample(tracker, 104.25, power=None)
  assert missing.current.power_kw is None
  assert missing.current.begins_segment
  waiting = sample(tracker, 104.5, parked=None)
  assert waiting.current.power_kw is None and waiting.samples is missing.samples
  for step in range(4, 18):
    assert sample(tracker, 104.5 + step * .25, parked=None) is None
  recovered = sample(tracker, 109.)
  assert recovered.elapsed_s == 9.
  assert recovered.current.power_kw == 5.6
  assert recovered.current.begins_segment
  for step in range(1, 48):
    sample(tracker, 109 + step * .25, power=0.)
  assert sample(tracker, 121., power=0.) is None
  assert sample(tracker, 121.25) is None


def test_while_park_is_unknown_the_chart_hides_and_old_session_expires():
  tracker = ChargeSession()
  start(tracker)
  for step in range(1, 5):
    waiting = sample(tracker, 103 + step * .25, parked=None)
    assert waiting.current.power_kw is None and waiting.elapsed_s == 3.
  for step in range(5, 49):
    assert sample(tracker, 103 + step * .25, parked=None) is None
  assert sample(tracker, 115.25) is None


def test_temperature_points_have_a_distinct_fresh_can_sweep():
  tracker = ChargeSession()
  start(tracker)
  first = sample(tracker, 103.25, temp_stamp=103.125)
  assert first.current.temp_elapsed_s == 3.125
  assert (first.current.temp_min_c, first.current.temp_mean_c, first.current.temp_max_c) == (15, 22, 29)
  duplicate = sample(tracker, 104.25, temp_stamp=103.125)
  assert duplicate.current.temp_elapsed_s == first.current.temp_elapsed_s
  next_point = sample(tracker, 105.25, temp_stamp=105.125)
  assert next_point.current.temp_elapsed_s == 5.125
  packet = wire(105.5, temp_stamp=105.125)
  packet['fields']['module_temps_c'].pop('source')
  record = snapshot(105.5)[1]
  record['battery_hud'] = packet
  no_temperature = tracker.update(remote_panel((105.5, record), 105.5), True, 105.5)
  assert no_temperature.current.temp_elapsed_s is None
  assert no_temperature.current.temp_max_c is None
  assert no_temperature.current.begins_temp_segment
  assert not no_temperature.current.begins_segment


def test_legacy_temperature_survives_but_chart_requires_a_current_complete_sweep():
  from hud_battery import BatteryPublisher, BatterySweeps

  def temp_page(start, values):
    prefix = b'\x00\x00\x00\x02' + bytes([start])
    return (prefix + b''.join(v.to_bytes(2, 'little') for v in values)).ljust(32, b'\x00')

  publisher = BatteryPublisher()
  publisher.sweeps = BatterySweeps(98.)
  first = temp_page(1, (1600,) * 13)
  last = temp_page(14, (1800, 1900))

  def read(now):
    packet = publisher._with_can_battery(packet_from_metrics({}, now), now)
    _, record = snapshot(now)
    record['battery_hud'] = packet
    return remote_panel((now, record), now)

  publisher.sweeps.feed(first, 99.)
  assert read(99.25).can_module_temps_c is None
  publisher.sweeps.feed(last, 99.625)
  complete = read(100.)
  assert complete.can_module_temps_c == (16.,) * 13 + (18., 19.)
  assert complete.can_module_temps_sampled_at == 99.
  publisher.sweeps.feed(first, 100.25)
  publisher.sweeps.feed(first, 100.5)
  interrupted = read(100.625)
  assert interrupted.value('module_temps_c') == complete.can_module_temps_c
  assert interrupted.can_module_temps_c is None

  publisher.sweeps.feed(last, 101.)
  assert read(101.1).can_module_temps_sampled_at == 100.5
  assert read(103.).can_module_temps_sampled_at == 100.5
  assert read(103.001).can_module_temps_c is None


@pytest.mark.parametrize('malformed_mono', [None, [], True, {'carState': True},
                                           {'carState': -1}, {'carState': 2**64}, {'carState': 10**500}])
def test_unknown_or_malformed_motion_proof_never_attests_park(malformed_mono):
  from hud_health import charging_parked

  now = 100.
  received, record = snapshot(now)
  record['mono'] = malformed_mono
  assert charging_parked((received, record), now) is None


def test_long_active_session_resamples_within_memory_bound():
  tracker = ChargeSession()
  start(tracker)
  for step in range(1, 20_001):
    now = 103 + step * .25
    history = sample(tracker, now, temp_stamp=now)
    assert len(history.samples) < CHARGE_HISTORY_LIMIT
  assert history.samples[0].elapsed_s == 0.
  assert 5002. < history.current.elapsed_s <= 5003.
  assert history.samples[-1].elapsed_s > 4900
  assert history.observed_energy_kwh == pytest.approx(history.elapsed_s * 5.6 / 3600)
  assert history.peak_input_kw == 5.6
  assert all(a.elapsed_s < b.elapsed_s for a, b in zip(history.samples, history.samples[1:]))


def test_cell_spread_input_requires_a_complete_fresh_tagged_voltage_sweep():
  from cluster_battery import panel_from_wire
  values = [3.72] * 107 + [3.73]
  packet = packet_from_metrics({'cell_voltages_v': (values, 99.)}, 100.)
  assert panel_from_wire(packet).can_cell_voltages_v is None
  packet['fields']['cell_voltages_v']['source'] = 'can'
  assert panel_from_wire(packet, 1.5).can_cell_voltages_v == tuple(values)
  assert panel_from_wire(packet, 1.501).can_cell_voltages_v is None
  packet['unverified_fields'] = ['cell_voltages_v']
  assert panel_from_wire(packet).can_cell_voltages_v is None
  packet.pop('unverified_fields')
  values[2] = None
  assert panel_from_wire(packet).can_cell_voltages_v is None


def test_parked_overview_keeps_original_temperature_source(monkeypatch):
  import cluster_renderer as renderer
  from cluster_battery import panel_from_wire
  from cluster_live import standby_state

  data = panel_from_wire(packet_from_metrics({'max_temp_c': (68., 10.), 'min_temp_c': (60., 10.)}, 10.))
  ui = renderer.ClusterUiRenderer(language='en', screen_mode=8)
  ui._charging_dashboard_active = True
  texts = []
  ui._draw_text = lambda text, x, y, *args, **kwargs: texts.append((text, y))
  ui._rounded_rect = lambda *args: None
  ui._ellipsize_text = lambda text, *args: text
  monkeypatch.setattr(renderer.rl, 'draw_line_ex', lambda *args: None)
  ui._draw_battery_panel(replace(standby_state(), battery=data))
  assert [(text, y) for text, y in texts if y in (121, 169) and text.endswith('°C')] == [
    ('68°C', 121), ('60°C', 121), ('Spread 8°C', 169),
  ]
  assert ('Battery coolant temp.', 273) in texts
  assert [text for text, y in texts if y == 273 and text.endswith('°C')] == ['In --°C', 'Out --°C']


def test_layout8_temperature_text_follows_native_pages_even_when_obd_disagrees(monkeypatch):
  import json
  import cluster_renderer as renderer
  from cluster_live import standby_state
  from hud_battery import BatteryPublisher, BatterySweeps
  from test_hud_can_cells import temp_page

  publisher = BatteryPublisher()
  publisher.sweeps = BatterySweeps(90.)
  publisher.sweeps.feed(temp_page(1, (1700,) * 13), 99.)
  ui = renderer.ClusterUiRenderer(language='en', screen_mode=8)
  texts = []
  ui._draw_text = lambda text, *args, **kwargs: texts.append(text)
  ui._rounded_rect = lambda *args: None
  ui._ellipsize_text = lambda text, *args: text
  monkeypatch.setattr(renderer.rl, 'draw_line_ex', lambda *args: None)

  def draw(now):
    texts.clear()
    aux = packet_from_metrics({'max_temp_c': (56, now), 'min_temp_c': (42, now)}, now)
    packet = publisher._with_can_battery(aux, now)
    wire = json.loads(json.dumps({'sent': now, 'battery_hud': packet}))
    ui._draw_battery_panel(replace(standby_state(), battery=remote_panel((500., wire), 500.01)))
    return tuple(texts)

  assert 'Spread --°C' in draw(99.2)
  publisher.sweeps.feed(temp_page(14, (1400, 2300)), 99.6)
  fresh = draw(99.8)
  assert {'14°C', '23°C', 'Spread 9°C'} <= set(fresh)
  assert '56°C' not in fresh and '42°C' not in fresh
  assert 'Spread --°C' in draw(102.)


def test_session_totals_use_observation_time_and_capture_subsecond_peak():
  tracker = ChargeSession()
  initial = start(tracker)
  assert initial.observed_energy_kwh == pytest.approx(3 * 5.6 / 3600)
  assert initial.peak_input_kw == 5.6
  # A fresh sample arriving between two chart updates must affect both totals.
  assert sample(tracker, 103.25, power=-30.) is initial
  for now in (103.5, 103.75, 104.):
    history = sample(tracker, now)
  expected = (3 * 5.6 + .25 * (5.6 + 30.) + .5 * 5.6) / 3600
  assert history.peak_input_kw == 30.
  assert history.observed_energy_kwh == pytest.approx(expected)

  # Four HUD updates can all represent the same power sample; no extra energy.
  def captured(arrival, stamp):
    received, record = snapshot(arrival)
    record['battery_hud']['can_estimates']['can_pack_power_kw']['age_s'] = arrival - stamp
    return tracker.update(remote_panel((received, record), arrival), True, arrival)

  captured(104.25, 104.)
  captured(104.5, 104.)
  missing = sample(tracker, 104.75, power=None)
  assert missing.observed_energy_kwh == pytest.approx(expected)
  # A delayed, older sample cannot undo a discontinuity or count the same time twice.
  captured(104.80, 104.40)
  captured(104.85, 104.39)
  captured(105., 105.)
  for now in (105.25, 105.5, 105.75, 106.):
    history = sample(tracker, now)
  assert history.observed_energy_kwh == pytest.approx(expected + 5.6 / 3600)
  held = sample(tracker, 106.1, parked=None)
  assert held.peak_input_kw == 30. and held.observed_energy_kwh == history.observed_energy_kwh
  resumed = sample(tracker, 106.25)
  assert resumed.observed_energy_kwh == history.observed_energy_kwh
  assert sample(tracker, 106.5, parked=False) is None
  for i in range(13):
    next_session = sample(tracker, 110 + i * .25, power=-2.)
  assert next_session.peak_input_kw == 2.
  assert next_session.observed_energy_kwh == pytest.approx(2. * 3 / 3600)


def test_sender_park_attestation_checks_both_speeds_and_both_clocks():
  from hud_protocol import battery_parked

  class SubMasterStub(dict):
    valid = {'carParams': True, 'carState': True}
    alive = {'carState': True}
    recv_time = {'carState': 100.}
    logMonoTime = {'carState': 99_900_000_000}

  cp = SimpleNamespace(carFingerprint='KIA_PV5', notCar=False)
  cs = SimpleNamespace(gearShifter='park', standstill=True, canValid=True, canTimeout=False,
                       vEgo=.00784, vEgoRaw=.00651)
  sm = SubMasterStub(carState=cs, carParams=cp)
  assert battery_parked(sm, 100.) is True
  assert battery_parked(sm, 100.25) is None
  cs.vEgoRaw = .101
  assert battery_parked(sm, 100.) is False
  cs.vEgoRaw, cs.vEgo = 0., -.101
  assert battery_parked(sm, 100.) is False
  cs.vEgo, cs.gearShifter = 0., 'drive'
  assert battery_parked(sm, 100.) is False
  cs.canTimeout = True
  assert battery_parked(sm, 100.) is None


def test_screen8_render_receives_graphs_only_from_attested_vehicle(monkeypatch):
  from cluster_live import standby_state
  import hud_health
  import hud_protocol

  renderer = hud_health.HealthRenderer(screen_mode=8)
  renderer._charge_session = ChargeSession()
  renderer._track_label_path = None
  now = 100.
  incoming = snapshot(now)
  rendered = []
  monkeypatch.setattr(hud_protocol, 'read_snapshot', lambda: incoming)
  monkeypatch.setattr(hud_health.time, 'monotonic', lambda: now)
  monkeypatch.setattr(hud_health, '_fresh', lambda *_: {})
  monkeypatch.setattr(hud_health.ClusterUiRenderer, 'render', lambda _, state, lights: rendered.append(state))
  # The sender supplies the certified near-zero park state, so a filtered UI
  # display speed outside the old detail-layout tolerance still shows the graph.
  state = replace(standby_state(), gear_text='P', speed_kph=.25)
  for step in range(13):
    now = 100 + step * .25
    incoming = snapshot(now, temp_stamp=now)
    renderer.render(state)
  charging = rendered[-1].charging_history
  assert charging.current.power_kw == 5.6
  assert charging.current.temp_max_c == 29
  assert renderer._charging_dashboard_active
  now += .25
  incoming = snapshot(now)
  incoming[1]['mono']['carState'] -= 295_000_000
  now += .02  # only source age violates the 0.3s budget
  renderer.render(state)
  waiting = rendered[-1].charging_history
  assert waiting.current.power_kw is None and waiting.current.temp_min_c is None
  assert waiting.samples is charging.samples
  now += .05
  incoming = snapshot(now, parked=True)
  renderer.render(state)
  assert not rendered[-1].charging_history.current.begins_segment
  assert rendered[-1].charging_history.current.begins_temp_segment
  now += .05
  incoming = snapshot(now, parked=False)
  renderer.render(state)
  assert rendered[-1].charging_history is None
  now += .05
  incoming = snapshot(now, parked=True)
  renderer.render(state)
  assert rendered[-1].charging_history is None
