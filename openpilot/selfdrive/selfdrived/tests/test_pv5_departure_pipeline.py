from types import SimpleNamespace as NS

import pytest

from openpilot.cereal import car, log
from openpilot.selfdrive.controls.lib.pv5_lead_departure_notice import Pv5LeadDepartureNotice
from openpilot.selfdrive.selfdrived import selfdrived
from openpilot.selfdrive.selfdrived.events import ET, Events


@pytest.mark.parametrize('mode', ['good', 'manual', 'other', 'invalid', 'fault', 'stale', 'dupe', 'reverse', 'lost'])
def test_event_pipeline(monkeypatch, mode):
  class SM(dict):
    valid = {'radarState': True}
    alive = {'radarState': mode != 'lost'}
    logMonoTime = {}
  clock = [10_000_000_000]
  monkeypatch.setattr(selfdrived, 'REPLAY', False)
  monkeypatch.setattr(selfdrived.time, 'monotonic_ns', lambda: clock[0])
  monkeypatch.setattr(selfdrived, 'boot_time_ns', lambda: clock[0] + 8_000_000_000)
  radar = log.RadarState.new_message()
  radar.radarErrors.radarFault = mode == 'fault'
  sm = SM(radarState=radar)
  cp = NS(brand='hyundai', carFingerprint='OTHER' if mode == 'other' else 'KIA_PV5', notCar=False)
  ctx = NS(CP=cp, sm=sm, events=Events(), pv5_lead_departure_notice=Pv5LeadDepartureNotice(),
           enabled=mode != 'manual', car_state_valid=mode != 'invalid')
  state = car.CarState.new_message(canValid=True, standstill=True, gearShifter='reverse' if mode=='reverse' else 'drive')
  n = 0
  for i in range(24):
    clock[0] += 50_000_000
    ctx.events.clear()
    ctx.car_state_mono_time = clock[0]
    sm.logMonoTime['radarState'] = clock[0] - (1_000_000_000 if mode == 'stale' else 10_000_000)
    state.pv5LeadDepartureMonoTime = selfdrived.boot_time_ns() - 5_000_000
    state.pv5LeadDepartureActive = i > 1
    radar.leadOne = dict(status=True, radar=True, radarTrackId=44, dRel=6 + i * .19, vRel=3.8)
    if i == 3 and mode == 'dupe':
      ctx.events.add(log.OnroadEvent.EventName.trafficSignChanged)
    selfdrived.SelfdriveD.update_pv5_lead_departure_notice(ctx, state)
    if log.OnroadEvent.EventName.pv5LeadDeparted in ctx.events.names:
      n += 1
      alerts = ctx.events.create_alerts([ET.PERMANENT])
      assert len(alerts) == 1
      assert alerts[0].audible_alert == car.CarControl.HUDControl.AudibleAlert.none
      assert alerts[0].alert_size == log.SelfdriveState.AlertSize.small
      assert alerts[0].alert_text_1 == '앞차가 출발했습니다'
  assert n == int(mode in ('good', 'manual'))
