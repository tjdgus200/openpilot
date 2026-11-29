from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from openpilot.cereal import log
from openpilot.selfdrive.controls.lib import desire_helper


@pytest.fixture
def scenario(monkeypatch):
  monkeypatch.setattr(desire_helper, 'Params', Mock())
  monkeypatch.setattr(desire_helper, 'CommandReader', lambda _scope: SimpleNamespace(read=lambda **kwargs: None))

  def setup(side, mode, raw, *, obstacle=None, torque=False, pv5=False):
    helper = desire_helper.DesireHelper()
    helper._update_params_periodic = lambda: None
    helper.laneLineCheck = mode
    helper.laneChangeBsd = 1
    car = SimpleNamespace(
      canValid=True, vEgo=20., aEgo=0., trailerConnected=False, gearShifter='drive', vehicleSensorsInvalid=False,
      steeringAngleDeg=0., steeringPressed=False, steeringTorque=0., leftBlinker=False, rightBlinker=False,
      leftLaneLine=10, rightLaneLine=10, leftBlindspot=False, rightBlindspot=False,
      pv5OemBlindspotLeft=False, pv5OemBlindspotRight=False,
    )
    setattr(car, side + 'LaneLine', raw)
    bsd_field = 'pv5OemBlindspot' + side.title() if pv5 else side + 'Blindspot'
    setattr(car, bsd_field, obstacle == 'bsd')
    def line(y):
      return SimpleNamespace(y=[y] * 33)
    model = SimpleNamespace(
      laneLines=[line(y) for y in (-5.4, -1.8, 1.8, 5.4)],
      laneLineProbs=[.99] * 4, roadEdges=[line(-8.), line(8.)],
      orientationRate=SimpleNamespace(z=[0.] * 16), meta=SimpleNamespace(desireState=[0.] * 8),
    )
    if obstacle == 'narrow':
      model.roadEdges[0 if side == 'left' else 1] = line(-3.6 if side == 'left' else 3.6)
    nav = SimpleNamespace(atcType='', carrotCmdIndex=0, carrotCmd='', carrotArg='')
    radar = SimpleNamespace(leadLeft=SimpleNamespace(status=False), leadRight=SimpleNamespace(status=False),
                            leadsLeft=(), leadsRight=(),
                            pv5LeftLaneRadarBlocked=False, pv5RightLaneRadarBlocked=False)
    if obstacle == 'radar':
      setattr(radar, 'lead' + side.title(), SimpleNamespace(status=True, dRel=3., vRel=0.))
    if obstacle == 'secondary-radar':
      setattr(radar, 'lead' + side.title(), SimpleNamespace(status=True, dRel=55., vRel=0., radarTrackId=3))
      setattr(radar, 'leads' + side.title(), (SimpleNamespace(
        status=True, dRel=16., dPath=3.5 if side == 'left' else -3.5, vRel=-12., radarTrackId=5,
      ),))
      setattr(radar, 'pv5' + side.title() + 'LaneRadarBlocked', True)

    def step(codes=(-1, -1), *, sensors_valid=True, active=True):
      helper.update(car, model, active, .5, nav, radar, pv5_lane_codes=codes if pv5 else None,
                    pv5_sensors_valid=sensors_valid if pv5 else False)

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
@pytest.mark.parametrize('codes', [(-1, -1), (11, 11), (20, 20), (21, 21)])
def test_pv5_driver_blink_starts_independent_of_marking(scenario, side, mode, codes):
  helper, _, _, _, _, step = scenario(side, mode, -1, pv5=True)
  step(codes)
  assert helper.lane_change_state == log.LaneChangeState.preLaneChange
  assert helper.lane_change_wait_reason == 'checkingLaneChange'
  step(codes)
  assert helper.lane_change_state == log.LaneChangeState.laneChangeStarting
  assert helper.lane_change_direction == getattr(log.LaneChangeDirection, side)
  assert helper.lane_change_wait_reason == ''


@pytest.mark.parametrize('side', ['left', 'right'])
@pytest.mark.parametrize('obstacle,reason', [
  ('bsd', 'blindspot'),
  ('radar', 'adjacentVehicle'),
  ('secondary-radar', 'adjacentVehicle'),
  ('invalid-source', 'laneSensorsUnavailable'),
  ('narrow', 'adjacentLaneUnavailable'),
])
def test_pv5_driver_safety_has_no_torque_or_navigation_bypass(scenario, side, obstacle, reason):
  helper, _, _, nav, _, step = scenario(side, 2, 10, obstacle=obstacle, torque=True, pv5=True)
  helper.laneChangeBsd = -1
  helper.laneChangeNeedTorque = 1
  nav.atcType = 'fork ' + side
  for _ in range(12):
    step((10, 10), sensors_valid=obstacle != 'invalid-source')
    assert helper.lane_change_state == log.LaneChangeState.preLaneChange
    assert helper.lane_change_wait_reason == reason


@pytest.mark.parametrize('side', ['left', 'right'])
@pytest.mark.parametrize('obstacle,blocked_ticks,reason', [('bsd', 39, 'blindspot'), ('radar', 4, 'adjacentVehicle')])
def test_pv5_driver_respects_obstacle_hold_before_start(scenario, side, obstacle, blocked_ticks, reason):
  helper, car, _, _, radar, step = scenario(side, 1, -1, obstacle=obstacle, pv5=True)
  for _ in range(3):
    step()
    assert helper.lane_change_state == log.LaneChangeState.preLaneChange
    assert helper.lane_change_wait_reason == reason
  setattr(car, 'pv5OemBlindspot' + side.title(), False)
  setattr(radar, 'lead' + side.title(), SimpleNamespace(status=False))
  for _ in range(blocked_ticks):
    step()
    assert helper.lane_change_state == log.LaneChangeState.preLaneChange
    assert helper.lane_change_wait_reason == reason + 'Hold'
  step()
  assert helper.lane_change_state == log.LaneChangeState.laneChangeStarting


def test_pv5_driver_keeps_stock_signal_delay(scenario):
  helper, _, _, nav, _, step = scenario('left', 1, 10, torque=True, pv5=True)
  helper.laneChangeDelay = .3
  nav.atcType = 'fork left'
  step((-1, -1), sensors_valid=False)
  for codes in ((10, 10), (11, 11), (20, 20), (-1, -1), (10, 10)):
    step(codes)
    assert helper.lane_change_state == log.LaneChangeState.preLaneChange
    assert helper.lane_change_wait_reason == 'signalDelay'
  for _ in range(2):
    step()
  assert helper.lane_change_state == log.LaneChangeState.laneChangeStarting


def test_pv5_driver_direction_change_restarts_stock_signal_delay(scenario):
  helper, car, _, _, _, step = scenario('left', 1, -1, obstacle='bsd', pv5=True)
  helper.laneChangeDelay = .3
  for _ in range(10):
    step()
    assert helper.lane_change_state == log.LaneChangeState.preLaneChange
  assert helper.lane_change_delay == 0.
  assert helper.lane_change_wait_reason == 'blindspot'
  car.leftBlinker, car.rightBlinker = False, True
  step()
  assert helper.lane_change_state == log.LaneChangeState.preLaneChange
  assert helper.lane_change_direction == log.LaneChangeDirection.right
  assert helper.lane_change_delay == .3
  assert helper.lane_change_wait_reason == 'signalDelay'
  for _ in range(5):
    step()
    assert helper.lane_change_state == log.LaneChangeState.preLaneChange
  for _ in range(2):
    step()
  assert helper.lane_change_state == log.LaneChangeState.laneChangeStarting


def test_pv5_driver_requires_configured_torque_when_all_sensors_are_clear(scenario):
  helper, car, _, _, _, step = scenario('left', 1, -1, pv5=True)
  helper.laneChangeNeedTorque = 1
  step()
  for _ in range(8):
    step()
    assert helper.lane_change_state == log.LaneChangeState.preLaneChange
    assert helper.lane_change_wait_reason == 'steeringTorqueRequired'
  car.steeringPressed = True
  car.steeringTorque = 1.
  step()
  assert helper.lane_change_state == log.LaneChangeState.laneChangeStarting


def test_pv5_driver_held_signal_for_next_lane_requires_torque(scenario):
  helper, car, _, _, _, step = scenario('left', 1, -1, pv5=True)
  step()
  step()
  helper.lane_change_state = log.LaneChangeState.laneChangeFinishing
  helper.lane_change_ll_prob = .99
  step()
  assert helper.next_lane_change
  step()
  assert helper.lane_change_state == log.LaneChangeState.preLaneChange
  assert helper.lane_change_wait_reason == 'steeringTorqueRequired'
  car.steeringPressed, car.steeringTorque = True, 1.
  step()
  assert helper.lane_change_state == log.LaneChangeState.laneChangeStarting
  assert helper.lane_change_wait_reason == ''


def test_pv5_driver_waits_for_undecided_lever(scenario):
  helper, car, _, _, _, step = scenario('left', 1, -1, pv5=True)
  helper.blinkerLatchedTurn = 30.
  car.blinkerLever = 1
  step()
  step()
  assert helper.lane_change_state == log.LaneChangeState.preLaneChange
  assert helper.lane_change_wait_reason == 'leverUndecided'
  car.blinkerLever = 0
  step()
  assert helper.lane_change_state == log.LaneChangeState.laneChangeStarting


def test_pv5_opposite_side_radar_and_bsd_do_not_block_requested_lane(scenario):
  helper, car, _, _, radar, step = scenario('left', 1, -1, pv5=True)
  car.pv5OemBlindspotRight = True
  radar.leadRight = SimpleNamespace(status=True, dRel=3., vRel=0.)
  radar.pv5RightLaneRadarBlocked = True
  step()
  step()
  assert helper.lane_change_state == log.LaneChangeState.laneChangeStarting


def test_pv5_secondary_hazard_keeps_driver_waiting_through_one_clear_scan(scenario):
  helper, _, _, _, radar, step = scenario('left', 1, -1, pv5=True)
  radar.pv5LeftLaneRadarBlocked = True
  step()
  step()
  radar.pv5LeftLaneRadarBlocked = False
  for _ in range(5):
    step()
    assert helper.lane_change_wait_reason == 'adjacentVehicleHold'
    assert not helper.lane_change_available_left
  step()
  assert helper.lane_change_available_left
  assert helper.lane_change_state == log.LaneChangeState.laneChangeStarting


def test_pv5_driver_bsd_hold_is_independent_of_navigation_bsd_setting(scenario):
  helper, car, _, _, _, step = scenario('left', 1, -1, pv5=True)
  helper.laneChangeBsd = -1
  car.pv5OemBlindspotLeft = True
  step()
  step()
  assert helper.lane_change_wait_reason == 'blindspot'
  assert helper.left.bsd_hold_counter == 0
  assert helper.left.pv5_driver_bsd_hold > 0


def test_pv5_driver_respects_lateral_engagement(scenario):
  helper, _, _, _, _, step = scenario('left', 1, -1, pv5=True)
  for _ in range(8):
    step(active=False)
    assert helper.lane_change_state == log.LaneChangeState.off
    assert helper.lane_change_wait_reason == ''


@pytest.mark.parametrize('codes,starts', [((-1, -1), False), ((11, 11), False), ((10, 10), True)])
def test_pv5_app_only_keeps_stock_marking_gate(scenario, codes, starts):
  helper, car, _, nav, _, step = scenario('right', 1, 10, pv5=True)
  car.rightBlinker = False
  step(codes)
  nav.carrotCmdIndex = 1
  nav.carrotCmd = 'LANECHANGE'
  nav.carrotArg = 'RIGHT'
  step(codes)
  assert helper.lane_change_state == log.LaneChangeState.preLaneChange
  step(codes)
  expected = log.LaneChangeState.laneChangeStarting if starts else log.LaneChangeState.preLaneChange
  assert helper.lane_change_state == expected
