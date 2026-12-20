"""Exercise the completion edge across model, selfdriveState, HUD and sound packets."""
from pathlib import Path

import pytest

from openpilot.cereal import car as car_schema, log
from openpilot.common.hud_lane_change_complete import is_lane_change_complete_alert, lane_change_complete_fresh
from openpilot.selfdrive.controls.tests.test_pv5_oem_lane_change import completion, finish_change, observe_crossing, scenario
from openpilot.selfdrive.selfdrived.pv5_lane_change_alert import (
  COMPLETE_CUE, COMPLETE_EVENT, LaneChangeCompleteNotice, can_play_lane_change_chime, completion_lateral_only,
)
from openpilot.selfdrive.selfdrived.tests.test_pv5_lane_change_complete_notice import SoundMessages, complete_meta, publish, sound_engine


@pytest.mark.parametrize('side,origin,queued', [('left', 'driver', True), ('right', 'driver', False),
                                              ('left', 'app', False), ('right', 'nav', False)])
def test_final_change_reaches_display_and_audio(completion, side, origin, queued, monkeypatch):
  monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / 'carrot' / 'cluster'))
  from cluster_route_replay import RouteLogParser

  helper, car, model, _, tick = completion(side, origin)
  notice = LaneChangeCompleteNotice(0)
  sound, _ = sound_engine()
  sound._lane_change_complete_start = 0
  for intermediate in ([True, False] if queued else [False]):
    observe_crossing(model, side, tick)
    if intermediate:
      setattr(car, side + 'BlinkerStalkCount', getattr(car, side + 'BlinkerStalkCount') + 1)
      tick()
    finish_change(helper, tick)
    event = helper.pv5_auto_lane_change_done_mono_time
    assert bool(event) != intermediate
    now = event or 1_000_000_000
    model_packet = log.Event.new_message(logMonoTime=now, valid=True)
    meta = model_packet.init('modelV2').meta
    meta.pv5AutoLaneChangeDoneMonoTime, meta.pv5AutoLaneChangeDoneDirection = event, helper.pv5_auto_lane_change_done_direction
    meta.laneChangeState, meta.laneChangeDirection = helper.lane_change_state, helper.lane_change_direction
    meta.laneChangeWaitReason = helper.lane_change_wait_reason
    alert_type = ('preLaneChangeLeft/warning' if meta.laneChangeDirection == 'left' else 'preLaneChangeRight/warning'
                  ) if meta.laneChangeState == 'preLaneChange' else ''
    with log.Event.from_bytes(model_packet.to_bytes()) as source:
      state = publish(notice, source.modelV2.meta, now=now+2_000_000, stamp=source.logMonoTime, alertType=alert_type)
    with log.Event.from_bytes(state.to_bytes()) as packet:
      hud = RouteLogParser()
      hud._update_selfdrive_state(packet.selfdriveState, now / 1e9)
      assert is_lane_change_complete_alert(hud.alert) != intermediate
      sound.update_lane_change_complete_audio(SoundMessages(packet.selfdriveState, stamp=packet.logMonoTime), packet.logMonoTime)
      assert (sound.current_alert == COMPLETE_CUE) != intermediate
    if intermediate:
      tick()
      assert helper.lane_change_state == log.LaneChangeState.laneChangeStarting


@pytest.mark.parametrize('fault', [
  None, 'lat_off', 'long_on', 'engaged', 'lat_disabled', 'stopped', 'temporary', 'permanent', 'invalid_sensors',
  'overriding', 'preEnabled', 'softDisabling', 'blocked', 'fcw', 'parked', 'invalid_inputs',
])
def test_lateral_only_completion_admission_and_withdrawal(fault):
  meta = complete_meta()
  now = meta.pv5AutoLaneChangeDoneMonoTime
  cs = car_schema.CarState.new_message(latEnabled=fault != 'lat_disabled', standstill=fault == 'stopped',
                                       steerFaultTemporary=fault == 'temporary', steerFaultPermanent=fault == 'permanent',
                                       vehicleSensorsInvalid=fault == 'invalid_sensors', gasPressed=True)
  cc = car_schema.CarControl.new_message(latActive=fault != 'lat_off', longActive=fault == 'long_on', enabled=fault == 'engaged')
  ss = log.SelfdriveState.new_message()
  if fault in ('overriding', 'preEnabled', 'softDisabling'):
    ss.state = fault
    ss.enabled = True
    ss.active = fault != 'preEnabled'
  if fault == 'parked':
    ss.parkedDashcamBlocking = True
  if fault == 'fcw':
    ss.alertType, ss.alertStatus = 'fcw/permanent', 'critical'
  if fault == 'blocked':
    meta.laneChangeState, meta.laneChangeWaitReason = 'preLaneChange', 'adjacentVehicleHold'
  notice = LaneChangeCompleteNotice(0)
  lateral = completion_lateral_only(ss, cs, cc)
  notice.update(ss, meta, now, now, valid=lateral and fault != 'invalid_inputs', lateral_only=lateral)
  assert (ss.alertType == COMPLETE_EVENT) == (fault is None)
  if fault == 'fcw':
    assert ss.alertType == 'fcw/permanent'
  if fault is None:
    assert not ss.active and not ss.enabled and not can_play_lane_change_chime(ss)
  # Loss of steering clears a held notice. Returning cannot replay the same ID.
  meta.laneChangeState = 'off'
  for active in (False, True):
    state = log.SelfdriveState.new_message()
    now += 10_000_000
    notice.update(state, meta, now, now, valid=active, lateral_only=active)
    assert not state.pv5LaneChangeCompleteMonoTime


@pytest.mark.parametrize('fault', [None, 'missing', 'stale', 'future', 'late_receive', 'dead', 'invalid', 'lat_off', 'long_on', 'engaged'])
def test_lateral_only_popup_and_audio_require_fresh_control(fault):
  meta = complete_meta()
  now = meta.pv5AutoLaneChangeDoneMonoTime
  packet = log.Event.new_message(logMonoTime=now, valid=True)
  LaneChangeCompleteNotice(0).update(packet.init('selfdriveState'), meta, now, now, valid=True, lateral_only=True)
  with log.Event.from_bytes(packet.to_bytes()) as message:
    ss = message.selfdriveState
    assert not ss.active and ss.alertType == COMPLETE_EVENT
    sm = SoundMessages(ss, stamp=now)
    sm.alive, sm.recv_time = {}, {}
    if fault != 'missing':
      sm['carControl'] = car_schema.CarControl.new_message(latActive=fault != 'lat_off', longActive=fault == 'long_on',
                                                          enabled=fault == 'engaged')
      sm.valid['carControl'] = fault != 'invalid'
      sm.alive['carControl'] = fault != 'dead'
      sm.logMonoTime['carControl'] = now + {'future': 1, 'stale': -250_000_000}.get(fault, 0)
      sm.recv_time['carControl'] = now * 1e-9 - (.25 if fault == 'late_receive' else 0.)
    sound, _ = sound_engine()
    sound.update_lane_change_complete_audio(sm, now)
    assert (sound.current_alert == COMPLETE_CUE) == (fault is None)
    assert lane_change_complete_fresh(ss, now, sm) == (fault is None)
    if fault is None:
      sm['carControl'].latActive = False
      sound.update_lane_change_complete_audio(sm, now + 10_000_000)
      assert sound.current_alert == car_schema.CarControl.HUDControl.AudibleAlert.none
      assert not lane_change_complete_fresh(ss, now + 10_000_000, sm)
