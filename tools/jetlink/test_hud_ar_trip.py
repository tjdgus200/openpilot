"""Onroad P summary uses only validated PV5 state and actual trip observations."""
from dataclasses import replace
from types import SimpleNamespace as NS
from unittest.mock import patch
import time
import pytest
import hud_health
import hud_protocol
from cluster_live import standby_state
from cluster_battery import packet_from_metrics, PV5_CAN_SOC_FIELD
from cluster_models import TripReportState


def test_park_after_ar_drive_records_only_this_session(monkeypatch):
  import hud_ar_trip
  ui = hud_health.HealthRenderer(language='ko', screen_mode=11)
  report = TripReportState(distance_m=14123, moving_time_s=1210, duration_s=1500, average_speed_kph=42.)
  observations = []
  def capture(renderer, state, lights):
    observations.append((renderer._ar_summary, state.trip_report))
  monkeypatch.setattr(hud_health.ClusterUiRenderer, 'render', capture)
  monkeypatch.setattr(hud_health, '_fresh', lambda *a: {})
  names = ('carState', 'carControl', 'controlsState')

  def frame(gear, elapsed, soc, start=100, stale=False):
    sent = start + elapsed
    now = time.monotonic()
    wire = dict(version=1, sent=sent, valid=dict.fromkeys(names, True), alive=dict.fromkeys(names, True),
                events=dict.fromkeys(names, 'AA=='), mono=dict.fromkeys(names, round((sent-.01)*1e9)),
                received=dict.fromkeys(names, sent-.01), params={'JetsonYoloEnabled': 'MA=='},
                battery_hud=packet_from_metrics({PV5_CAN_SOC_FIELD: (soc, sent)}, sent))
    state = replace(standby_state(), gear_text=gear, onroad=True, is_real_pv5=True, speed_kph=22. if gear=='D' else 0.,
                    trip_report=report, trip_start_ns=start*10**9, trip_driving=gear=='D',
                    pv5_hud_gear=None if gear=='D' else gear)
    with patch.object(hud_protocol, 'read_snapshot', return_value=(now - (.7 if stale else 0.), wire)):
      ui.render(state)
    assert ui.screen_mode == 11
    return observations[-1]

  assert not frame('D', 1, 81.)[0]
  frame('D', 2.1, 80.)
  frame('D', 5, 79.)
  summary, result = frame('P', 6, 78.)
  assert summary and result.distance_m == 14123
  assert hud_ar_trip.net_soc(result.soc_history) == 2.
  assert any(y is None for x, y in result.soc_history)
  assert not frame('R', 7, 79.)[0]
  assert not frame('P', 8, 78., stale=True)[0]
  assert not frame('D', 9, 79.)[0]
  assert not frame('P', 1, 82., start=300)[1].soc_history


def test_only_confirmed_onroad_park_without_charging_or_urgent_warning():
  from hud_ar_trip import eligible
  park = replace(standby_state(), is_real_pv5=True, onroad=True, gear_text='P', pv5_hud_gear='P', speed_kph=0.)
  assert eligible(park, True, False, None)
  for args in ((False, False, None), (True, True, None), (True, False, object())):
    assert not eligible(park, *args)
  for changes in (dict(gear_text='D'), dict(gear_text='R'), dict(is_real_pv5=False), dict(onroad=False),
                  dict(pv5_hud_gear=None), dict(speed_kph=.11), dict(speed_kph=float('nan')),
                  dict(alert=NS(status=2)), dict(speed_kph=None)):
    assert not eligible(replace(park, **changes), True, False, None)


@pytest.mark.parametrize('trace,expected', [((), None), (((1., 50.),), None),
  (((1., 72.), (2., None), (6., 67.2)), 4.8), (((1., 40.), (2., 43.)), -3.),
  (((1., 40.), (2., 40.)), 0.), (((1., 0.), (1., 3.)), None)])
def test_net_soc_is_observed_delta_not_energy(trace, expected):
  from hud_ar_trip import net_soc
  assert net_soc(trace) == expected
