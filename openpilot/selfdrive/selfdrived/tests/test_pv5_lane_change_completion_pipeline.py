"""Exercise the completion edge across model, selfdriveState, HUD and sound packets."""
from pathlib import Path

import pytest

from openpilot.cereal import log
from openpilot.common.hud_lane_change_complete import is_lane_change_complete_alert
from openpilot.selfdrive.controls.tests.test_pv5_oem_lane_change import completion, finish_change, observe_crossing, scenario
from openpilot.selfdrive.selfdrived.pv5_lane_change_alert import COMPLETE_CUE, LaneChangeCompleteNotice
from openpilot.selfdrive.selfdrived.tests.test_pv5_lane_change_complete_notice import SoundMessages, publish, sound_engine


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
