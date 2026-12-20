from pathlib import Path

import pytest

from openpilot.cereal import car, log
from openpilot.selfdrive.selfdrived.pv5_lane_change_alert import apply_lane_change_popup


NOW = 2_000_000_000


class Messages(dict):
  pass


@pytest.fixture
def sources():
  sm = Messages(modelV2=log.ModelDataV2.new_message(), carControl=car.CarControl.new_message(latActive=True))
  sm.valid = dict.fromkeys(sm, True)
  sm.alive = dict.fromkeys(sm, True)
  sm.logMonoTime = dict.fromkeys(sm, NOW)
  cs = car.CarState.new_message(canValid=True, gearShifter='drive')
  event = log.Event.new_message()
  event.init('selfdriveState')
  return event, cs, sm


@pytest.mark.parametrize('direction', ['left', 'right'])
@pytest.mark.parametrize('state,reason,detail', [
  ('preLaneChange', 'blindspot', '사각지대에 물체 감지'),
  ('preLaneChange', 'blindspotHold', '사각지대가 비었는지 재확인 중'),
  ('preLaneChange', 'adjacentVehicle', '옆 차선 차량과 간격 부족'),
  ('preLaneChange', 'navigationUnavailable', '경로 안내 데이터 수신 확인 중'),
  ('preLaneChange', 'signalDelay', '설정한 깜빡이 대기시간 적용 중'),
  ('preLaneChange', 'steeringTorqueRequired', '변경 방향으로 핸들 조작 대기'),
  ('preLaneChange', 'checkingLaneChange', '차선 변경 조건 확인 중'),
  ('laneChangeStarting', '', ''), ('laneChangeFinishing', '', ''),
])
def test_existing_display_packet_contains_direction_phase_and_reason(sources, monkeypatch, direction, state, reason, detail):
  monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / 'carrot' / 'cluster'))
  from cluster_route_replay import RouteLogParser

  event, cs, sm = sources
  waiting = state == 'preLaneChange'
  meta = sm['modelV2'].meta
  meta.laneChangeState, meta.laneChangeDirection, meta.laneChangeWaitReason = state, direction, reason
  ss = event.selfdriveState
  ss.alertType = f'preLaneChange{direction.title()}/warning' if waiting else 'laneChange/warning'
  if reason == 'blindspot':
    ss.alertType = 'laneChangeBlocked/warning'
    ss.alertSound = 'bsdWarning'
  apply_lane_change_popup(ss, cs, sm, NOW)
  label = '왼쪽' if direction == 'left' else '오른쪽'
  title = f'{label} 자동 차선 변경 ' + ('대기 중' if waiting else '진행 중')
  assert (ss.alertText1, ss.alertText2, str(ss.alertSize)) == (title, detail, 'mid' if waiting else 'small')
  with log.Event.from_bytes(event.to_bytes()) as packet:
    hud = RouteLogParser()
    hud._update_selfdrive_state(packet.selfdriveState, 2.)
    assert (hud.alert.text1, hud.alert.text2, hud.alert.size) == (title, detail, 2 if waiting else 1)
    assert str(packet.selfdriveState.alertSound) == ('bsdWarning' if reason == 'blindspot' else 'none')


@pytest.mark.parametrize('case', ['critical', 'invalid', 'old', 'future', 'disengaged', 'cancelled', 'wrong_side'])
def test_does_not_replace_other_alerts_or_draw_old_maneuvers(sources, case):
  event, cs, sm = sources
  ss, meta = event.selfdriveState, sm['modelV2'].meta
  meta.laneChangeState, meta.laneChangeDirection = 'preLaneChange', 'left'
  ss.alertType = 'preLaneChangeLeft/warning'
  if case == 'critical':
    ss.alertType, ss.alertSize, ss.alertText1 = 'fcw/permanent', 'full', 'BRAKE!'
  elif case == 'invalid':
    sm.valid['carControl'] = False
  elif case == 'old':
    sm.logMonoTime['modelV2'] -= 500_000_001
  elif case == 'future':
    sm.logMonoTime['carControl'] += 1
  elif case == 'disengaged':
    sm['carControl'].latActive = False
  elif case == 'cancelled':
    meta.laneChangeState = 'off'
  else:
    meta.laneChangeDirection = 'right'
  before = ss.to_dict()
  apply_lane_change_popup(ss, cs, sm, NOW)
  assert ss.to_dict() == before
