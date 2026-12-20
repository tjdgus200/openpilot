"""PV5 lane-change notices and their display-only priority rules."""
from openpilot.cereal import log
from openpilot.common.hud_driving_feedback import pv5_lateral_only


WAIT_EVENTS = {'preLaneChangeLeft/warning': 'left', 'preLaneChangeRight/warning': 'right', 'laneChangeBlocked/warning': None}
ACTIVE_EVENT = 'laneChange/warning'
CHIME_TYPE = 'pv5LaneChangeStart'
CHIME_WINDOW_NS = 200_000_000
CHIME_DURATION_MS = 400
CHIME_REST_MS = 800
COMPLETE_EVENT = 'pv5LaneChangeComplete/warning'
COMPLETE_CUE = 'pv5LaneChangeComplete'
COMPLETE_CUE_MS = 480
COMPLETE_HOLD_NS = 1_500_000_000
LANE_CHANGE_EVENTS = frozenset((*WAIT_EVENTS, ACTIVE_EVENT))
DIRECTIONS = {'left': '왼쪽', 'right': '오른쪽'}
WAIT_REASONS = {
  'blindspot': '사각지대에 물체 감지',
  'blindspotHold': '사각지대가 비었는지 재확인 중',
  'adjacentVehicle': '옆 차선 차량과 간격 부족',
  'adjacentVehicleHold': '옆 차선 차량과의 간격 재확인 중',
  'navigationUnavailable': '경로 안내 데이터 수신 확인 중',
  'laneSensorsUnavailable': '사각지대·전방 레이더 수신 확인 중',
  'adjacentLaneUnavailable': '옆 차선 진입 폭 확인 중',
  'laneBoundary': '차선 경계 조건 미충족',
  'signalDelay': '설정한 깜빡이 대기시간 적용 중',
  'steeringTorqueRequired': '변경 방향으로 핸들 조작 대기',
  'leverUndecided': '깜빡이 레버 입력 확인 중',
}


def completion_lateral_only(state, cs, control):
  return (pv5_lateral_only(state, control) and cs.latEnabled and not cs.standstill
          and not (cs.steerFaultTemporary or cs.steerFaultPermanent or cs.vehicleSensorsInvalid))


class LaneChangeCompleteNotice:
  def __init__(self, start_ns):
    self._accept_after = start_ns
    self._last_event = 0
    self._visible_event = 0
    self._retained_wait_side = None

  def update(self, ss, meta, now, stamp, *, valid, lateral_only=False):
    # The model retains the ID briefly. Consume a blocked event immediately.
    event = meta.pv5AutoLaneChangeDoneMonoTime
    fresh_event = self._last_event < event <= stamp <= now
    if fresh_event:
      self._last_event = event
    if not valid:
      self._accept_after = max(self._accept_after, now)
    phase = str(meta.laneChangeState)
    done_side = str(meta.pv5AutoLaneChangeDoneDirection)
    ready_event = (fresh_event and event > max(self._accept_after, ss.pv5ParkedResumeMonoTime)
                   and now - event <= CHIME_WINDOW_NS and done_side in ('left', 'right'))
    retained_side = done_side if ready_event else self._retained_wait_side
    # Finishing with a held signal can leave a passive torque wait in the FSM.
    # A confirmed final completion may cover that wait, but never a blocker
    # or a wait opened by another maneuver after the original signal cleared.
    retained_wait = (phase == 'preLaneChange' and retained_side is not None
                     and str(meta.laneChangeDirection) in ('none', retained_side)
                     and meta.laneChangeWaitReason in ('', 'checkingLaneChange', 'steeringTorqueRequired'))
    idle = phase == 'off' and meta.desire == 'none'
    quiet = (ss.active or lateral_only) and _quiet_lane_change_alert(ss, allow_wait=idle or retained_wait)
    if (not valid or not (idle or retained_wait) or ss.parkedDashcamBlocking
        or not quiet or ss.alertSound != 'none'):
      self._visible_event = 0
      self._retained_wait_side = None
      return
    if ready_event:
      self._visible_event = event
    self._retained_wait_side = retained_side if retained_wait else None
    if 0 <= now - self._visible_event < COMPLETE_HOLD_NS and self._visible_event > 0:
      ss.pv5LaneChangeCompleteMonoTime = self._visible_event
      ss.alertType = COMPLETE_EVENT
      ss.alertSize = log.SelfdriveState.AlertSize.small
      ss.alertText1 = '자동 차선변경 완료'
      ss.alertText2 = '추가 차선변경 없음'
    else:
      self._visible_event = 0
      self._retained_wait_side = None


def _quiet_lane_change_alert(state, *, allow_wait):
  permitted = state.alertType in ('', ACTIVE_EVENT) or (allow_wait and WAIT_EVENTS.get(state.alertType) is not None)
  return state.alertStatus == 'normal' and permitted


def can_play_lane_change_chime(state, *, allow_wait=False):
  return state.active and _quiet_lane_change_alert(state, allow_wait=allow_wait)


def carried_lane_change_wait_direction(state):
  if state.active and state.alertStatus == 'normal' and state.alertSound == 'none':
    return WAIT_EVENTS.get(state.alertType)
  return None


def apply_lane_change_popup(ss, car, sm, now_ns):
  event = ss.alertType
  if event not in WAIT_EVENTS and event != ACTIVE_EVENT:
    return
  if not car.canValid or car.canTimeout or car.gearShifter != 'drive':
    return
  for name, limit_ns in (('modelV2', 500_000_000), ('carControl', 300_000_000)):
    if not (sm.alive[name] and sm.valid[name] and 0 < sm.logMonoTime[name] <= now_ns
            and now_ns - sm.logMonoTime[name] <= limit_ns):
      return
  if not sm['carControl'].latActive:
    return
  meta = sm['modelV2'].meta
  direction = str(meta.laneChangeDirection)
  waiting = meta.laneChangeState == 'preLaneChange'
  if waiting and direction == 'none' and car.leftBlinker != car.rightBlinker:
    direction = 'left' if car.leftBlinker else 'right'
  side = DIRECTIONS.get(direction)
  if not side:
    return
  if event == ACTIVE_EVENT and meta.laneChangeState in ('laneChangeStarting', 'laneChangeFinishing'):
    ss.alertText1 = f'{side} 자동 차선 변경 진행 중'
    ss.alertText2 = ''
    ss.alertSize = log.SelfdriveState.AlertSize.small
  elif event in WAIT_EVENTS and waiting:
    # A brief AlertManager hold can overlap a new request on the opposite side.
    if WAIT_EVENTS[event] not in (None, direction):
      return
    ss.alertText1 = f'{side} 자동 차선 변경 대기 중'
    ss.alertText2 = WAIT_REASONS.get(meta.laneChangeWaitReason, '차선 변경 조건 확인 중')
    ss.alertSize = log.SelfdriveState.AlertSize.mid
