"""Korean copy for the live, display-only PV5 lane-change wait reason."""


def pv5_lane_change_wait_text(sm, now, onroad_since):
  if not sm.alive.get("modelV2") or not sm.valid.get("modelV2"):
    return None
  received = sm.recv_time.get("modelV2", 0.0)
  published = sm.logMonoTime.get("modelV2", 0) / 1e9
  if not (0 < onroad_since <= published <= received <= now and now - published <= 0.5):
    return None

  meta = sm["modelV2"].meta
  if str(meta.laneChangeState) != "preLaneChange":
    return None
  direction = {"left": "왼쪽", "right": "오른쪽"}.get(str(meta.laneChangeDirection))
  reason = _WAIT_REASONS.get(getattr(meta, "laneChangeWaitReason", ""))
  return (f"{direction} 차선 변경 대기", reason) if direction and reason else None


_WAIT_REASONS = {
  "blindspot": "사각지대 차량 감지",
  "blindspotHold": "사각지대 경고 해제 대기",
  "adjacentVehicle": "옆 차선 차량과 간격 부족",
  "adjacentVehicleHold": "옆 차선 차량 확인 대기",
  "adjacentLaneUnavailable": "옆 차선 확인 안 됨",
  "adjacentLaneWidth": "옆 차선 폭 조건 미충족",
  "laneBoundary": "차선 경계 조건 미충족",
  "laneBoundaryTorque": "차선 경계 조건 미충족 · 조향 입력 필요",
  "laneDelay": "설정한 시작 지연 대기",
  "laneLever": "방향지시등 레버 동작 확인 중",
  "laneMarkingUnknown": "차선 종류 확인 대기",
  "laneSensorsUnavailable": "차선변경 센서 정보 대기",
  "laneSolid": "실선 감지",
  "laneTorque": "운전자의 조향 입력 대기",
  "oemLaneSolid": "순정 카메라 실선 표시",
  "oemLaneStale": "순정 카메라 차선 신호 수신 대기",
  "oemLaneUnknown": "순정 카메라 점선 확인 안 됨",
  "visionLaneStale": "차선 인식 결과 수신 대기",
}
