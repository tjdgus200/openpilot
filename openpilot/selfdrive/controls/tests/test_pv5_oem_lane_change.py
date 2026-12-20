import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from openpilot.cereal import log
from openpilot.selfdrive.controls.lib import desire_helper


@pytest.fixture
def scenario(monkeypatch):
  monkeypatch.setattr(desire_helper, 'Params', Mock())

  def setup(side, mode, raw, *, obstacle=None, torque=False, pv5=False, helper_class=desire_helper.DesireHelper):
    helper_module = sys.modules[helper_class.__module__]
    monkeypatch.setattr(helper_module, 'Params', Mock())
    helper = helper_class()
    helper._update_params_periodic = lambda: None
    helper.laneLineCheck = mode
    helper.laneChangeBsd = 1
    car = SimpleNamespace(
      canValid=True, vEgo=20., aEgo=0., trailerConnected=False, gearShifter='drive', vehicleSensorsInvalid=False,
      steeringAngleDeg=0., steerFaultTemporary=False, steerFaultPermanent=False, steeringPressed=False, steeringTorque=0., leftBlinker=False, rightBlinker=False,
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

    completion_now_ns = 1_000_000_000

    def step(codes=(-1, -1), *, sensors_valid=True, atc_valid=True, bsd_valid=True, active=True, indicator_valid=True,
             lane_change_prob=.5, frame_gap_ns=50_000_000, completion_enabled=False):
      nonlocal completion_now_ns
      completion_now_ns += frame_gap_ns
      helper.update(car, model, active, lane_change_prob, nav, radar, pv5_lane_codes=codes if pv5 else None,
                    pv5_sensors_valid=pv5 and sensors_valid, pv5_atc_valid=pv5 and atc_valid, pv5_bsd_valid=pv5 and bsd_valid,
                    indicator_valid=indicator_valid,
                    pv5_completion_now_ns=completion_now_ns if pv5 and completion_enabled and indicator_valid else 0)

    for _ in range(24):
      step()
    setattr(car, side + 'Blinker', True)
    car.steeringPressed = torque
    car.steeringTorque = (1. if side == 'left' else -1.) if torque else 0.
    return helper, car, model, nav, radar, step

  return setup


@pytest.fixture
def completion(scenario):
  def begin(side='right', origin='driver', pv5=True, helper_class=desire_helper.DesireHelper, concurrent_atc=False):
    helper, car, model, nav, _, step = scenario(side, 1, 10, pv5=pv5, helper_class=helper_class)
    car.leftBlinkerStalkCount = car.rightBlinkerStalkCount = 0
    if origin != 'driver':
      setattr(car, side + 'Blinker', False)
    if concurrent_atc:
      nav.atcType = 'fork ' + side
    if origin == 'app':
      nav.carrotCmd, nav.carrotArg, nav.carrotCmdIndex = 'LANECHANGE', side.upper(), 1
    elif origin == 'nav':
      nav.atcType = 'fork ' + side
      # The first type change is filtered and the real start must use the
      # existing dashed-line admission (right) or torque confirmation (left).
      step((10, 10), completion_enabled=True)

    def tick(lane_change_prob=.5, **kwargs):
      step((10, 10), lane_change_prob=lane_change_prob, completion_enabled=True, **kwargs)

    tick()
    if concurrent_atc and helper.lane_change_state == log.LaneChangeState.off:
      tick()
    assert helper.lane_change_state == log.LaneChangeState.preLaneChange
    if origin == 'nav':
      car.steeringPressed = True
      car.steeringTorque = 1. if side == 'left' else -1.
    tick()
    car.steeringPressed = False
    assert helper.lane_change_state == log.LaneChangeState.laneChangeStarting
    assert helper.pv5_auto_lane_change_done_mono_time == 0
    return helper, car, model, nav, tick

  return begin


def observe_crossing(model, side, tick):
  # Approach, relabel and settle in the next lane with coherent left/right lines.
  sign = -1. if side == 'left' else 1.
  for center in (0., -1., -1.3, -1.55, 1.3, 1.15, 1., .6, .3, 0.):
    model.laneLines[1].y = [sign * center - 1.8] * 33
    model.laneLines[2].y = [sign * center + 1.8] * 33
    tick()


def finish_change(helper, tick):
  for _ in range(11):
    assert helper.pv5_auto_lane_change_done_mono_time == 0
    tick(0.)
  assert helper.lane_change_state == log.LaneChangeState.laneChangeFinishing
  for _ in range(21):
    if helper.lane_change_state != log.LaneChangeState.laneChangeFinishing:
      break
    assert helper.pv5_auto_lane_change_done_mono_time == 0
    tick(0.)
  assert helper.lane_change_state in (log.LaneChangeState.preLaneChange, log.LaneChangeState.off)


@pytest.mark.parametrize('side', ['left', 'right'])
@pytest.mark.parametrize('origin', ['driver', 'app', 'nav'])
def test_pv5_completion_after_natural_finish(completion, side, origin):
  helper, car, model, _, tick = completion(side, origin)
  observe_crossing(model, side, tick)
  finish_change(helper, tick)
  done = helper.pv5_auto_lane_change_done_mono_time
  assert done > 0
  assert helper.pv5_auto_lane_change_done_direction == getattr(log.LaneChangeDirection, side)
  for _ in range(9):
    tick()
    assert helper.pv5_auto_lane_change_done_mono_time == done
  tick()
  assert helper.pv5_auto_lane_change_done_mono_time == 0
  assert helper.pv5_auto_lane_change_done_direction == log.LaneChangeDirection.none


def test_pv5_completion_waits_for_last_queued_change(completion):
  helper, car, model, _, tick = completion()
  observe_crossing(model, 'right', tick)
  car.rightBlinkerStalkCount += 1
  tick()
  finish_change(helper, tick)
  assert helper.lane_change_state == log.LaneChangeState.preLaneChange
  assert helper.pv5_auto_lane_change_done_mono_time == 0
  tick()
  assert helper.lane_change_state == log.LaneChangeState.laneChangeStarting
  observe_crossing(model, 'right', tick)
  finish_change(helper, tick)
  assert helper.pv5_auto_lane_change_done_mono_time > 0


def test_pv5_atc_cancel_stops_real_production_trace(completion):
  helper, _, _, nav, tick = completion(origin='nav')
  assert helper.lane_change_state == log.LaneChangeState.laneChangeStarting
  assert helper.auto_turn_signal == log.LaneChangeDirection.right
  nav.atcType = 'fork right canceled'
  for _ in range(5):
    tick()
    assert helper.lane_change_state == log.LaneChangeState.off
    assert helper.desire == log.Desire.none
    assert helper.auto_turn_signal == log.LaneChangeDirection.none
    assert helper.pv5_auto_lane_change_done_mono_time == 0


@pytest.mark.parametrize('side', ['left', 'right'])
@pytest.mark.parametrize('phase', ['starting', 'finishing'])
@pytest.mark.parametrize('cue,torque_kind,pressed,cancel', [
  ('active', 'opposite', True, True),
  ('canceled', 'none', False, True),
  ('lost', 'opposite', True, True),
  ('lost', 'none', False, False),
  ('active', 'same', True, False),
])
def test_pv5_atc_cancel_cases(completion, side, phase, cue, torque_kind, pressed, cancel):
  helper, car, _, nav, tick = completion(side=side, origin='nav')
  assert helper._pv5_atc_execution_origin == 'fork ' + side
  assert helper._pv5_atc_execution_direction == getattr(log.LaneChangeDirection, side)
  if phase == 'finishing':
    for _ in range(12):
      tick(0.)
    assert helper.lane_change_state == log.LaneChangeState.laneChangeFinishing
  nav.atcType = {'active': 'fork ' + side, 'canceled': 'fork ' + side + ' canceled', 'lost': ''}[cue]
  sign = 1. if side == 'left' else -1.
  torque = {'none': 0., 'same': sign, 'opposite': -sign}[torque_kind]
  car.steeringTorque, car.steeringPressed = torque, pressed
  tick(0. if phase == 'finishing' else .5)
  if cancel:
    assert helper.lane_change_state == log.LaneChangeState.off
    assert helper.lane_change_direction == log.LaneChangeDirection.none
    assert helper.desire == log.Desire.none
    assert helper.auto_turn_signal == log.LaneChangeDirection.none
    assert helper.pv5_auto_lane_change_done_mono_time == 0
    assert helper._pv5_atc_execution_origin == ''
    assert helper._pv5_atc_execution_direction == log.LaneChangeDirection.none
  else:
    assert helper.lane_change_state == (log.LaneChangeState.laneChangeFinishing if phase == 'finishing'
                                        else log.LaneChangeState.laneChangeStarting)
    assert helper.auto_turn_signal == getattr(log.LaneChangeDirection, side)


def test_pv5_atc_countersteer_after_cue_loss_stops_the_change(completion):
  helper, car, _, nav, tick = completion(origin='nav')
  nav.atcType = ''
  tick(atc_valid=False)
  assert helper.lane_change_state == log.LaneChangeState.laneChangeStarting
  assert helper.auto_turn_signal == log.LaneChangeDirection.right
  car.steeringPressed, car.steeringTorque = True, 1.
  tick(atc_valid=False)
  assert helper.lane_change_state == log.LaneChangeState.off
  assert helper.auto_turn_signal == log.LaneChangeDirection.none


@pytest.mark.parametrize('origin', ['driver', 'app'])
def test_pv5_atc_cancel_does_not_claim_driver_or_app_lane_change(completion, origin):
  helper, _, _, nav, tick = completion(origin=origin, concurrent_atc=True)
  assert helper.lane_change_state == log.LaneChangeState.laneChangeStarting
  assert helper._pv5_completion_atc_type == ''
  assert helper._pv5_atc_execution_origin == ''
  nav.atcType = 'fork right canceled'
  tick()
  assert helper.lane_change_state == log.LaneChangeState.laneChangeStarting


def test_stale_fork_cancel_cue_is_ignored(completion):
  helper, _, _, nav, tick = completion(origin='nav')
  nav.atcType = 'fork right canceled'
  tick(atc_valid=False)
  assert helper.lane_change_state == log.LaneChangeState.laneChangeStarting
  assert helper.auto_turn_signal == log.LaneChangeDirection.right


def test_other_vehicle_atc_cancel_behavior_is_unchanged(completion):
  helper, car, _, nav, tick = completion(origin='nav', pv5=False)
  assert helper.lane_change_state == log.LaneChangeState.laneChangeStarting
  nav.atcType = 'fork right canceled'
  car.steeringPressed, car.steeringTorque = True, 1.
  tick()
  assert helper.lane_change_state == log.LaneChangeState.laneChangeStarting


@pytest.mark.parametrize('fault', ['no-crossing', 'low-confidence-crossing', 'sensor', 'model-frame', 'gap', 'clock-reversal',
                                  'lat-inactive', 'timeout', 'opposite-torque', 'steering-fault',
                                  'brake', 'cruise-cancel', 'hazard', 'stale-atc', 'canceled-atc',
                                  'new-app'])
def test_pv5_completion_withholds_on_unverified_or_aborted_change(completion, fault):
  helper, car, model, nav, tick = completion(origin='nav' if fault in ('stale-atc', 'canceled-atc') else 'driver')
  if fault == 'low-confidence-crossing':
    model.laneLineProbs[2] = 0.
  if fault != 'no-crossing':
    observe_crossing(model, 'right', tick)
  model.laneLineProbs[2] = .99
  for _ in range(11):
    tick(0.)
  assert helper.lane_change_state == log.LaneChangeState.laneChangeFinishing
  if fault == 'opposite-torque':
    car.steeringPressed, car.steeringTorque = True, 1.
  elif fault == 'timeout':
    helper.lane_change_timer = desire_helper.LANE_CHANGE_TIME_MAX + .01
  elif fault == 'steering-fault':
    car.steerFaultTemporary = True
  elif fault == 'brake':
    car.brakePressed = True
  elif fault == 'cruise-cancel':
    car.cruiseCancelState = True
  elif fault == 'hazard':
    car.leftBlinker = car.rightBlinker = True
  elif fault == 'canceled-atc':
    nav.atcType = 'fork right canceled'
  elif fault == 'new-app':
    nav.carrotCmd, nav.carrotArg, nav.carrotCmdIndex = 'LANECHANGE', 'LEFT', 2
  for _ in range(30):
    tick(0., sensors_valid=fault != 'sensor', indicator_valid=fault != 'model-frame',
         frame_gap_ns=-1 if fault == 'clock-reversal' else 200_000_000 if fault == 'gap' else 50_000_000,
         active=fault != 'lat-inactive', atc_valid=fault != 'stale-atc')
    assert helper.pv5_auto_lane_change_done_mono_time == 0


def test_other_vehicle_completion_fields_stay_clear(completion):
  helper, _, model, _, tick = completion(pv5=False)
  observe_crossing(model, 'right', tick)
  finish_change(helper, tick)
  assert helper.pv5_auto_lane_change_done_mono_time == 0
  assert helper.pv5_auto_lane_change_done_direction == log.LaneChangeDirection.none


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


@pytest.mark.parametrize('side', ['left', 'right'])
@pytest.mark.parametrize('request_kind', ['navigation', 'app'])
@pytest.mark.parametrize('blocked', ['occupied', 'invalid-sensors', 'stale-navigation'])
def test_pv5_automatic_requests_cannot_bypass_current_sensor_gate(scenario, side, request_kind, blocked):
  helper, car, _, nav, _, step = scenario(side, 2, 10, obstacle='bsd' if blocked == 'occupied' else None,
                                           torque=True, pv5=True)
  setattr(car, side + 'Blinker', False)
  helper.laneChangeBsd = -1
  if request_kind == 'navigation':
    nav.atcType = 'fork ' + side
  else:
    nav.carrotCmd, nav.carrotArg, nav.carrotCmdIndex = 'LANECHANGE', side.upper(), 1
  for _ in range(3):
    step((10, 10), sensors_valid=blocked != 'invalid-sensors', atc_valid=blocked != 'stale-navigation')
    assert helper.desire == log.Desire.none
    assert helper.lane_change_state != log.LaneChangeState.laneChangeStarting
  assert helper.lane_change_direction == getattr(log.LaneChangeDirection, side)
  assert helper.lane_change_wait_reason == {
    'occupied': 'blindspot', 'invalid-sensors': 'laneSensorsUnavailable', 'stale-navigation': 'navigationUnavailable',
  }[blocked]


def test_pv5_right_atc_rechecks_clear_white_dashed_without_repeating(scenario, monkeypatch):
  helper, car, _, nav, radar, step = scenario('right', 1, 10, pv5=True)
  car.rightBlinker = False
  nav.atcType = 'fork right'
  clock = 10.0
  monkeypatch.setattr(desire_helper.time, 'monotonic', lambda: clock)
  radar.leadsRight = [SimpleNamespace(status=True, dRel=20., vRel=-6.)]
  for _ in range(9):
    clock += .05
    step((10, 10))
    assert helper.lane_change_state != log.LaneChangeState.laneChangeStarting
  assert helper.lane_change_state == log.LaneChangeState.preLaneChange
  assert helper.lane_change_wait_reason == 'adjacentVehicle'

  radar.leadsRight = []
  for _ in range(2):
    clock += .05
    step((10, 10))
    assert helper.lane_change_state == log.LaneChangeState.preLaneChange
  clock += .05
  step((10, 10), atc_valid=False)
  for _ in range(4):
    clock += .05
    step((10, 10))
    assert helper.lane_change_state == log.LaneChangeState.preLaneChange
  for _ in range(2):
    clock += .05
    step((10, 10))
  assert helper.lane_change_state == log.LaneChangeState.laneChangeStarting

  helper.lane_change_state = log.LaneChangeState.laneChangeFinishing
  helper.lane_change_ll_prob = .99
  step((10, 10))
  assert helper.next_lane_change
  for _ in range(12):
    clock += .05
    step((10, 10))
    assert helper.lane_change_state == log.LaneChangeState.preLaneChange


@pytest.mark.parametrize('already_crossed', [False, True])
@pytest.mark.parametrize('same_side,bsd_valid', [(True, True), (False, True), (True, False)])
def test_pv5_live_bsd_withdraws_only_before_same_side_crossing(scenario, already_crossed, same_side, bsd_valid):
  helper, car, _, nav, _, step = scenario('left', 1, 10, pv5=True)
  car.leftBlinker = False
  nav.carrotCmd, nav.carrotArg, nav.carrotCmdIndex = 'LANECHANGE', 'LEFT', 1
  step((10, 10))
  step((10, 10))
  assert helper.lane_change_state == log.LaneChangeState.laneChangeStarting
  if already_crossed:
    helper.crossing.since = 0.
  setattr(car, 'pv5OemBlindspotLeft' if same_side else 'pv5OemBlindspotRight', True)
  step((10, 10), bsd_valid=bsd_valid)
  if not already_crossed and same_side and bsd_valid:
    assert helper.lane_change_state == log.LaneChangeState.preLaneChange
    assert helper.desire == log.Desire.none
    assert helper.lane_change_ll_prob == 1.
    step((10, 10))
    assert helper.lane_change_state == log.LaneChangeState.preLaneChange
    assert helper.lane_change_wait_reason == 'blindspot'
  else:
    assert helper.lane_change_state == log.LaneChangeState.laneChangeStarting



def test_pv5_driver_signaled_change_keeps_existing_handoff(scenario):
  helper, car, _, _, _, step = scenario('left', 1, -1, pv5=True)
  step()
  step()
  car.pv5OemBlindspotLeft = True
  step()
  assert helper.lane_change_state == log.LaneChangeState.laneChangeStarting


def test_pv5_intersection_turn_remains_separate_from_lane_change(scenario):
  helper, car, _, nav, _, step = scenario('right', 1, 10, obstacle='bsd', pv5=True)
  car.rightBlinker = False
  car.vEgo = 5.
  nav.atcType = 'turn right'
  step((10, 10))
  step((10, 10), sensors_valid=False)
  assert helper.desire == log.Desire.turnRight
  assert helper.lane_change_state == log.LaneChangeState.off


@pytest.mark.parametrize('fault', ['untrusted-at-start', 'missing', 'near', 'relabel', 'invalid-frame', 'clock-gap', 'elapsed'])
def test_pv5_navigation_bsd_requires_continuous_early_boundary_tracking(scenario, monkeypatch, fault):
  helper, car, model, nav, _, step = scenario('right', 1, 10, pv5=True)
  clock = 10.0
  monkeypatch.setattr(desire_helper.time, 'monotonic', lambda: clock)
  car.rightBlinker = False
  nav.carrotCmd, nav.carrotArg, nav.carrotCmdIndex = 'LANECHANGE', 'RIGHT', 1
  step((10, 10))
  step((10, 10), indicator_valid=fault != 'untrusted-at-start')
  assert helper.lane_change_state == log.LaneChangeState.laneChangeStarting

  if fault == 'missing':
    model.laneLineProbs[2] = 0.
  elif fault == 'near':
    model.laneLines[2].y = [1.15] * 33
  elif fault == 'relabel':
    model.laneLines[2].y = [2.6] * 33
  elif fault == 'clock-gap':
    clock += .16
  elif fault == 'elapsed':
    for _ in range(5):
      clock += .1
      step((10, 10))
  step((10, 10), indicator_valid=fault != 'invalid-frame')
  model.laneLineProbs[2] = .99
  model.laneLines[2].y = [1.8] * 33
  car.pv5OemBlindspotRight = True
  step((10, 10))
  assert helper.lane_change_state == log.LaneChangeState.laneChangeStarting
  assert helper.desire == log.Desire.laneChangeRight


@pytest.mark.parametrize('side', ['left', 'right'])
@pytest.mark.parametrize('case', [
  'crossed', 'weak-reacquire-only', 'single-jump', 'returned',
  'wrong-direction', 'weak-finish',
])
def test_pv5_completion_tracks_directional_crossing_during_confidence_dropout(completion, side, case):
  helper, _, model, _, tick = completion(side, origin='app')
  direction = -1 if side == 'left' else 1

  def observe(center_y, confidence):
    # Shift every lane line coherently, retaining a 3.6 m lane width.
    for line, offset in zip(model.laneLines, (-5.4, -1.8, 1.8, 5.4), strict=True):
      line.y = [center_y + offset] * 33
    model.laneLineProbs[1:3] = [confidence, confidence]
    tick()
    assert helper.pv5_auto_lane_change_done_mono_time == 0

  for _ in range(5):
    observe(0., .95)

  if case == 'weak-reacquire-only':
    for _ in range(20):
      observe(0., .25)
  elif case == 'single-jump':
    boundary = model.laneLines[1 if side == 'left' else 2]
    boundary.y = [direction * .25] * 33
    tick()
    assert helper.pv5_auto_lane_change_done_mono_time == 0
  else:
    movement = -direction if case == 'wrong-direction' else direction
    for step in range(1, 11):
      observe(-movement * .15 * step, .95 if step <= 6 else .25)
    observe(-movement * 1.55, .25)
    if case == 'returned':
      for step in range(10, -1, -1):
        observe(-movement * .15 * step, .25 if step >= 7 else .9)
    else:
      # The crossed boundary is now on the opposite side of the ego vehicle.
      # The two newly assigned boundaries start at distances of 0.5 and 3.1 m.
      observe(movement * 1.3, .25)
      for step in range(8, -1, -1):
        confidence = .25 if step >= 5 or case == 'weak-finish' else .9
        observe(movement * .15 * step, confidence)

  for _ in range(5):
    observe(0., .25 if case == 'weak-finish' else .9)
  finish_change(helper, tick)

  if case == 'crossed':
    assert helper.pv5_auto_lane_change_done_mono_time > 0
    assert helper.pv5_auto_lane_change_done_direction == getattr(log.LaneChangeDirection, side)
  else:
    assert helper.pv5_auto_lane_change_done_mono_time == 0
    assert helper.pv5_auto_lane_change_done_direction == log.LaneChangeDirection.none
