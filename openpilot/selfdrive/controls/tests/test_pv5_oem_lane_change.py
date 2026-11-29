from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from openpilot.cereal import log
from openpilot.selfdrive.carrot.xiaoge.jetson_lane import JetsonLaneObservation, MAX_AGE_NS
from openpilot.selfdrive.controls.lib import desire_helper


@pytest.fixture
def scenario(monkeypatch):
  monkeypatch.setattr(desire_helper, 'Params', Mock())
  monkeypatch.setattr(desire_helper, 'CommandReader', lambda _scope: SimpleNamespace(read=lambda **kwargs: None))

  def setup(side, mode, raw, *, obstacle=None, torque=False):
    helper = desire_helper.DesireHelper()
    helper._update_params_periodic = lambda: None
    helper.laneLineCheck = mode
    helper.laneChangeBsd = 1
    car = SimpleNamespace(
      canValid=True, vEgo=20., aEgo=0., trailerConnected=False, gearShifter='drive', vehicleSensorsInvalid=False,
      steeringAngleDeg=0., steeringPressed=False, steeringTorque=0., leftBlinker=False, rightBlinker=False,
      leftLaneLine=10, rightLaneLine=10, leftBlindspot=False, rightBlindspot=False,
    )
    # Exercise Carrot's normal input contract. No separate PV5 camera code or Jetson metadata is required.
    setattr(car, side + 'LaneLine', raw)
    setattr(car, side + 'Blindspot', obstacle == 'bsd')
    def line(y):
      return SimpleNamespace(y=[y] * 33)
    model = SimpleNamespace(
      laneLines=[line(y) for y in (-5.4, -1.8, 1.8, 5.4)],
      laneLineProbs=[.99] * 4, roadEdges=[line(-8.), line(8.)],
      orientationRate=SimpleNamespace(z=[0.] * 16), meta=SimpleNamespace(desireState=[0.] * 8),
    )
    nav = SimpleNamespace(atcType='', carrotCmdIndex=0, carrotCmd='', carrotArg='')
    radar = SimpleNamespace(leadLeft=SimpleNamespace(status=False), leadRight=SimpleNamespace(status=False),
                            leadsLeft=(), leadsRight=())
    if obstacle == 'radar':
      setattr(radar, 'lead' + side.title(), SimpleNamespace(status=True, dRel=3., vRel=0.))

    def step(codes=None):
      helper.update(car, model, True, .5, nav, radar, pv5_lane_codes=codes)

    for _ in range(24):
      step()
    setattr(car, side + 'Blinker', True)
    car.steeringPressed = torque
    car.steeringTorque = (1. if side == 'left' else -1.) if torque else 0.
    return helper, car, model, nav, radar, step

  return setup


@pytest.mark.parametrize('side', ['left', 'right'])
@pytest.mark.parametrize('mode,raw,torque,allowed', [
  (0, 10, False, True), (0, 11, False, True), (0, 20, False, False),
  (1, 10, False, True), (1, 11, False, False), (1, 15, False, True),
  (1, 20, False, True), (1, 21, False, False), (1, -1, False, False),
  (2, 11, False, False), (2, 11, True, True),
])
def test_carrot_line_policy_uses_shared_side_input(scenario, side, mode, raw, torque, allowed):
  helper, _, _, _, _, step = scenario(side, mode, raw, torque=torque)
  step()
  assert helper.lane_change_state == log.LaneChangeState.preLaneChange
  step()
  expected = log.LaneChangeState.laneChangeStarting if allowed else log.LaneChangeState.preLaneChange
  assert helper.lane_change_state == expected


@pytest.mark.parametrize('side', ['left', 'right'])
@pytest.mark.parametrize('obstacle', ['bsd', 'radar'])
def test_carrot_side_hold_blocks_and_releases(scenario, side, obstacle):
  helper, car, _, _, radar, step = scenario(side, 1, 10, obstacle=obstacle)
  for _ in range(6):
    step()
  assert helper.lane_change_state == log.LaneChangeState.preLaneChange
  setattr(car, side + 'Blindspot', False)
  setattr(radar, 'lead' + side.title(), SimpleNamespace(status=False))
  for _ in range(45):
    step()
  assert helper.lane_change_state == log.LaneChangeState.laneChangeStarting


@pytest.mark.parametrize('side', ['left', 'right'])
@pytest.mark.parametrize('mode', [0, 1, 2])
def test_pv5_requires_selected_side_onnx_even_with_nav_torque_and_oem_dashes(scenario, side, mode):
  helper, _, _, nav, _, step = scenario(side, mode, 10, torque=True)
  nav.atcType = 'fork ' + side
  unknown_side = (-1, 10) if side == 'left' else (10, -1)
  for _ in range(10):
    step(unknown_side)
    assert helper.lane_change_state == log.LaneChangeState.preLaneChange
    assert not getattr(helper, side).lane_change_available_geom
  step((10, 10))
  assert helper.lane_change_state == log.LaneChangeState.laneChangeStarting
  step((-1, -1))
  assert helper.lane_change_state == log.LaneChangeState.laneChangeStarting


@pytest.mark.parametrize('side', ['left', 'right'])
def test_pv5_follows_onnx_when_oem_disappears_or_disagrees(scenario, side):
  helper, car, _, _, _, step = scenario(side, 1, 10)
  for _ in range(4):
    step((11, 11))   # OEM dashed, ONNX solid
  assert helper.lane_change_state == log.LaneChangeState.preLaneChange
  setattr(car, side + 'LaneLine', -1)
  step((10, 10))
  assert helper.lane_change_state == log.LaneChangeState.laneChangeStarting


def test_pv5_reacquisition_does_not_skip_turn_signal_delay(scenario):
  helper, _, _, _, _, step = scenario('left', 1, 10)
  helper.laneChangeDelay = 1.
  for _ in range(3):
    step((-1, 10))
  for _ in range(4):
    step((10, 10))
    assert helper.lane_change_state == log.LaneChangeState.preLaneChange
  for _ in range(20):
    step((10, 10))
  assert helper.lane_change_state == log.LaneChangeState.laneChangeStarting


@pytest.mark.parametrize('elapsed_ns, starts', [(MAX_AGE_NS, True), (MAX_AGE_NS + 1, False)])
def test_blinker_after_source_capture_uses_original_timestamp(scenario, elapsed_ns, starts):
  helper, car, _, _, _, step = scenario('left', 1, 10)
  car.leftBlinker = False
  observer = JetsonLaneObservation()
  peer = SimpleNamespace(lane_color_available=True)
  sof = 9_000_000_000
  observer.request(peer, sof, 1, camera_frame=101, enabled=True)
  observer.publish(SimpleNamespace(), sof + 30_000_000, (sof, 3, 2, 0, .93, 0., 6.), .25)
  step(observer.lane_codes(sof + 30_000_000, .25))
  car.leftBlinker = True
  car.leftLaneLine = 0
  step(observer.lane_codes(sof + 200_000_000, .25))
  assert helper.lane_change_state == log.LaneChangeState.preLaneChange
  step(observer.lane_codes(sof + elapsed_ns, .25))
  expected = log.LaneChangeState.laneChangeStarting if starts else log.LaneChangeState.preLaneChange
  assert helper.lane_change_state == expected
