from dataclasses import replace
from pathlib import Path
import sys

import pytest

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).resolve().parents[2] / 'openpilot/selfdrive/carrot/cluster')]
import hud_health
import hud_protocol
from cluster_battery import BatteryPanelData, PV5_CAN_SOC_FIELD, packet_from_metrics
from cluster_live import standby_state
from cluster_trip_report import SOC_HISTORY_LIMIT, TripSocHistory


def battery(value=75.0, age=0.0, field=PV5_CAN_SOC_FIELD):
  return BatteryPanelData(((field, value, age),))


@pytest.mark.parametrize('data', [BatteryPanelData(), battery(age=0.51), battery(age=-1.0),
                                  battery(True), battery(float('nan')), battery(101.0),
                                  battery(field='can_soc_2fa_percent'), battery(field='soc_percent')])
def test_missing_or_invalid_soc_never_creates_an_observation(data):
  trip = TripSocHistory()
  trip.update(100, 2.0, True, data)
  assert trip.snapshot == ()


def test_first_observation_has_source_time_and_repeated_packet_does_not_fill_history():
  trip = TripSocHistory()
  trip.update(100, 2.20, True, battery(0.0, 0.20))
  trip.update(100, 2.24, True, battery(0.0, 0.24))
  trip.update(100, 3.20, True, BatteryPanelData())
  assert trip.snapshot == ((2.0, 0.0),)
  assert trip.elapsed_s == 3.20
  trip.update(100, 3.10, True, battery(0.5))
  assert trip.snapshot == ((2.0, 0.0),)


def test_unknown_park_and_new_trip_preserve_only_current_driving_history():
  trip = TripSocHistory()
  trip.update(100, 1.0, True, battery(85.0))
  trip.update(None, 3.0, False, battery(95.0))
  trip.update(100, 10.0, False, battery(96.0))
  assert trip.snapshot == ((1.0, 85.0),)
  assert trip.elapsed_s == 1.0
  trip.update(100, 11.0, True, battery(84.0))
  assert trip.snapshot == ((1.0, 85.0), (2.5, None), (11.0, 84.0))
  trip.update(200, 0.25, False, battery(97.0))
  assert trip.snapshot == ()
  assert trip.elapsed_s == 0.0
  trip.update(200, 1.0, True, battery(98.0))
  assert trip.snapshot == ((1.0, 98.0),)


def test_long_trip_compaction_keeps_first_latest_and_gap():
  trip = TripSocHistory()
  for elapsed in range(4 * 60 * 60 + 1):
    value = 95.0 if elapsed < 110 else 72.0
    data = BatteryPanelData() if 110 <= elapsed <= 300 else battery(value)
    trip.update(100, float(elapsed), True, data)
  assert trip.snapshot[0] == (0.0, 95.0)
  assert trip.snapshot[-1] == (4.0 * 60 * 60, 72.0)
  assert len(trip.snapshot) <= 2 * SOC_HISTORY_LIMIT
  assert any(value is None and 110 <= elapsed <= 300 for elapsed, value in trip.snapshot)
  assert all(a[0] < b[0] for a, b in zip(trip.snapshot, trip.snapshot[1:]))


def test_jetson_render_populates_report_from_fresh_socket_snapshot(monkeypatch):
  renderer = hud_health.HealthRenderer(screen_mode=8)
  monkeypatch.setattr(renderer, '_trip_soc_history', TripSocHistory())
  monkeypatch.setattr(renderer, '_trip_soc', hud_health.TripSocUsage())
  monkeypatch.setattr(hud_health, '_fresh', lambda *_: {})
  rendered = []
  monkeypatch.setattr(hud_health.ClusterUiRenderer, 'render', lambda _, state, lights: rendered.append(state))
  state = replace(standby_state(), onroad=True, gear_text='D', trip_start_ns=100_000_000_000, trip_driving=True)

  def render(now, soc, *, car_age=0.0, soc_age=0.0, current=state):
    record = {'sent': now, 'received': {'carState': now - car_age},
              'events': {'carState': 'present'}, 'alive': {'carState': True}, 'valid': {'carState': True},
              'battery_hud': packet_from_metrics({PV5_CAN_SOC_FIELD: (soc, now - soc_age)}, now)}
    monkeypatch.setattr(hud_health.time, 'monotonic', lambda: now)
    monkeypatch.setattr(hud_protocol, 'read_snapshot', lambda: (now, record))
    renderer.render(current)
    return rendered[-1].trip_report

  assert render(101.0, 80.0, soc_age=0.25).soc_history == ((0.75, 80.0),)
  assert render(103.0, 0.0, car_age=0.4).soc_history == ((0.75, 80.0),)
  assert render(104.0, 79.0, soc_age=0.6).soc_elapsed_s == 4.0
  assert render(105.0, 78.0).soc_history == ((0.75, 80.0), (2.25, None), (5.0, 78.0))
  assert render(106.0, 82.0, current=replace(state, gear_text='P', trip_driving=False)).soc_elapsed_s == 5.0
  assert render(107.0, 0.0, current=replace(state, trip_start_ns=None)) is None
  assert render(109.0, 0.0, current=replace(state, trip_start_ns=108_000_000_000, trip_driving=False)) is None
  assert render(110.0, 90.0, current=replace(state, trip_start_ns=109_000_000_000)).soc_history == ((1.0, 90.0),)
