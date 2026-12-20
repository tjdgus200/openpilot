from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from openpilot.cereal import car, log
from openpilot.common.basedir import BASEDIR
from openpilot.selfdrive.selfdrived.pv5_lane_change_alert import (
  ACTIVE_EVENT, CHIME_TYPE, can_play_lane_change_chime, carried_lane_change_wait_direction,
)
from openpilot.selfdrive.selfdrived.pv5_lane_change_chime import LaneChangeChime, intersection_direction
from openpilot.selfdrive.ui.soundd import SAMPLE_RATE, AudibleAlert, Soundd, read_maneuver_ding, sound_list


NS = 1_000_000_000


class Messages(dict):
  updated = {'selfdriveState': True, 'carrotMan': False}
  valid = {'selfdriveState': True}


@pytest.fixture
def inputs():
  cs = car.CarState.new_message(canValid=True, gearShifter='drive', vEgo=15.)
  model = log.ModelDataV2.new_message()
  control = car.CarControl.new_message(latActive=True)
  return cs, model, control


def tick(chime, inputs, ms, *, valid=True, quiet=True, stamp_ms=None, state=None, turn_side=None):
  now = NS + ms * 1_000_000
  stamp = now if stamp_ms is None else NS + stamp_ms * 1_000_000
  if state is None:
    return chime.update(now, *inputs, stamp=stamp, valid=valid, quiet=quiet, turn_side=turn_side)
  return chime.update(now, *inputs, stamp=stamp, valid=valid,
                      quiet=can_play_lane_change_chime(state) and state.alertSound == 'none',
                      carried_pre_direction=carried_lane_change_wait_direction(state), active_alert=state.alertType == ACTIVE_EVENT, turn_side=turn_side)


@pytest.mark.parametrize('side', ['left', 'right'])
def test_committed_lane_change_after_wait_preserves_single_pulse(inputs, side):
  cs, model, _ = inputs
  chime = LaneChangeChime()
  setattr(cs, f'{side}Blinker', True)
  model.meta.laneChangeDirection = side
  model.meta.laneChangeState = 'preLaneChange'
  assert tick(chime, inputs, 0) == 0
  model.meta.desire = f'laneChange{side.capitalize()}'
  model.meta.laneChangeState = 'laneChangeStarting'
  assert tick(chime, inputs, 50) == NS + 50_000_000
  assert tick(chime, inputs, 100) == NS + 50_000_000
  assert tick(chime, inputs, 200) == NS + 50_000_000
  assert tick(chime, inputs, 300) == NS + 50_000_000
  assert tick(chime, inputs, 350, valid=False) == 0
  assert tick(chime, inputs, 400) == 0
  model.meta.laneChangeState = 'laneChangeFinishing'
  assert tick(chime, inputs, 450) == 0
  model.meta.laneChangeState = 'off'
  for ms in range(500, 1050, 50):
    assert tick(chime, inputs, ms) == 0
  model.meta.laneChangeState = 'laneChangeStarting'
  assert tick(chime, inputs, 1050) == NS + 1_050_000_000


@pytest.mark.parametrize('blocked', ['bsd', 'oem_bsd', 'hazard', 'turn', 'invalid', 'stale', 'future', 'standby', 'warning'])
def test_committed_lane_change_requires_coherent_fresh_admission(inputs, blocked):
  cs, model, control = inputs
  chime = LaneChangeChime()
  model.meta.laneChangeState, model.meta.laneChangeDirection, model.meta.desire = 'laneChangeStarting', 'left', 'laneChangeLeft'
  if blocked == 'bsd':
    cs.leftBlindspot = True
  elif blocked == 'oem_bsd':
    cs.pv5OemBlindspotLeft = True
  elif blocked == 'hazard':
    cs.leftBlinker = cs.rightBlinker = True
  elif blocked == 'turn':
    model.meta.desire = 'turnLeft'
  elif blocked == 'standby':
    control.latActive = False
  assert tick(chime, inputs, 200, valid=blocked != 'invalid', quiet=blocked != 'warning',
              stamp_ms={'stale': 0, 'future': 250}.get(blocked)) == 0
  if blocked in ('bsd', 'oem_bsd', 'warning'):
    cs.leftBlindspot = cs.pv5OemBlindspotLeft = False
    assert tick(chime, inputs, 250) == 0


def test_reversed_model_timestamp_cannot_begin_a_chime(inputs):
  _, model, _ = inputs
  chime = LaneChangeChime()
  assert tick(chime, inputs, 100) == 0
  model.meta.laneChangeState, model.meta.laneChangeDirection, model.meta.desire = 'laneChangeStarting', 'left', 'laneChangeLeft'
  assert tick(chime, inputs, 110, stamp_ms=90) == 0
  assert tick(chime, inputs, 120, stamp_ms=100) == 0
  assert tick(chime, inputs, 150) == NS + 150_000_000


@pytest.mark.parametrize('side', ['left', 'right'])
def test_committed_lane_change_survives_carried_same_side_silent_wait(inputs, side):
  _, model, _ = inputs
  chime = LaneChangeChime()
  state = log.SelfdriveState.new_message(active=True, alertType=f'preLaneChange{side.capitalize()}/warning')
  model.meta.laneChangeState, model.meta.laneChangeDirection = 'preLaneChange', side
  assert tick(chime, inputs, 0, state=state) == 0
  model.meta.laneChangeState, model.meta.desire = 'laneChangeStarting', f'laneChange{side.capitalize()}'
  assert tick(chime, inputs, 50, state=state) == 0
  state.alertType = ''
  assert tick(chime, inputs, 60, stamp_ms=50, state=state) == 0
  state.alertType = ACTIVE_EVENT
  assert tick(chime, inputs, 70, stamp_ms=50, state=state) == NS + 50_000_000
  assert tick(chime, inputs, 150, state=state) == NS + 50_000_000
  for ms in range(300, 2_000, 50):
    latest_pulse_ms = 50 + ((ms - 50) // 1200) * 1200
    assert tick(chime, inputs, ms, state=state) == NS + latest_pulse_ms * 1_000_000


@pytest.mark.parametrize('case', ['opposite', 'bsd_label', 'audible', 'dm_label', 'critical', 'bsd_after_wait', 'expired'])
def test_silent_wait_exception_does_not_defer_conflicts_or_stale_cues(inputs, case):
  cs, model, _ = inputs
  chime = LaneChangeChime()
  state = log.SelfdriveState.new_message(active=True, alertType='preLaneChangeRight/warning')
  model.meta.laneChangeState, model.meta.laneChangeDirection, model.meta.desire = 'laneChangeStarting', 'right', 'laneChangeRight'
  if case in ('opposite', 'bsd_label', 'dm_label'):
    state.alertType = {'opposite': 'preLaneChangeLeft/warning', 'bsd_label': 'laneChangeBlocked/warning',
                       'dm_label': 'driverDistracted2/permanent'}[case]
  elif case == 'audible':
    state.alertSound = 'prompt'
  elif case == 'critical':
    state.alertStatus = 'critical'
  assert tick(chime, inputs, 0, state=state) == 0
  if case == 'bsd_after_wait':
    cs.pv5OemBlindspotRight = True
    assert tick(chime, inputs, 10, stamp_ms=0, state=state) == 0
    cs.pv5OemBlindspotRight = False
  if case == 'expired':
    for ms in range(50, 250, 50):
      assert tick(chime, inputs, ms, state=state) == 0
  state.alertType, state.alertStatus, state.alertSound = ACTIVE_EVENT, 'normal', 'none'
  assert tick(chime, inputs, 250 if case == 'expired' else 50, state=state) == 0


def set_prediction(model, control, side):
  model.meta.desireState = [0.1, 0.02, 0.03, 0.8 if side == 'left' else 0.05, 0.8 if side == 'right' else 0.05]
  model.laneLineProbs = [.9, .9, .9, .9]
  lanes = model.init('laneLines', 4)
  for lane, lateral in zip(lanes, [-5.4, -1.8, 1.8, 5.4], strict=True):
    lane.x = [float(i * 5) for i in range(13)]
    lane.y = [lateral] * 13
  sign = -1 if side == 'left' else 1
  model.position.t = [0., 1., 2., 2.5, 3.]
  model.position.x = [0., 15., 30., 37.5, 45.]
  model.position.y = [0., .6 * sign, 1.5 * sign, 2.0 * sign, 2.4 * sign]
  control.actuators.curvature = .002 * sign


@pytest.mark.parametrize('side', ['left', 'right'])
def test_inferred_lane_change_requires_multiple_fresh_model_samples(inputs, side):
  _, model, control = inputs
  chime = LaneChangeChime()
  set_prediction(model, control, side)
  for ms in (0, 40, 50, 100, 150):
    assert tick(chime, inputs, ms, stamp_ms=0 if ms == 40 else None) == 0
  assert tick(chime, inputs, 200) == NS + 200_000_000
  assert tick(chime, inputs, 250) == NS + 200_000_000
  model.meta.laneChangeState, model.meta.laneChangeDirection = 'laneChangeStarting', side
  model.meta.desire = f'laneChange{side.capitalize()}'
  assert tick(chime, inputs, 350) == NS + 200_000_000
  assert tick(chime, inputs, 450) == NS + 200_000_000


@pytest.mark.parametrize('case', ['path_only', 'score_only', 'opposite_path', 'turn', 'no_target_lane', 'low_speed', 'driver'])
def test_no_warning_from_ambiguous_prediction(inputs, case):
  cs, model, control = inputs
  chime = LaneChangeChime()
  set_prediction(model, control, 'left')
  if case == 'path_only':
    model.meta.desireState = [1., 0., 0., 0., 0.]
  elif case == 'score_only':
    model.position.y = [0.] * 5
  elif case == 'opposite_path':
    model.meta.desireState = [.1, .02, .03, .05, .8]
  elif case == 'turn':
    model.meta.desireState = [.05, .8, .01, .6, .05]
  elif case == 'no_target_lane':
    model.laneLineProbs = [0., 1., 1., 1.]
  elif case == 'low_speed':
    cs.vEgo = 5.
  else:
    cs.steeringPressed = True
  assert all(tick(chime, inputs, ms) == 0 for ms in range(0, 400, 50))


def sound_state(**kwargs):
  return log.SelfdriveState.new_message(active=True, pv5LaneChangeChimeMonoTime=NS, **kwargs)


def sound_fixture():
  snd = Soundd.__new__(Soundd)
  snd._lane_change_chime_start = 0
  snd.current_alert = AudibleAlert.none
  snd.current_alert_type = ''
  snd.current_sound_frame = 0
  snd.manual_bsd = SimpleNamespace(eligible=False)
  snd.current_volume = 1.0
  snd.carrot_count_down = 0
  snd.loaded_sounds = {AudibleAlert.prompt: np.ones(100), CHIME_TYPE: np.ones(100)}
  return snd


@pytest.mark.parametrize('alert_type', ['', 'laneChange/warning'])
def test_soundd_delivers_ding_once_and_bsd_preempts(alert_type):
  snd = sound_fixture()
  state = sound_state(alertType=alert_type)
  messages = Messages(selfdriveState=state)
  snd.update_lane_change_audio(messages, NS)
  assert snd.current_alert == CHIME_TYPE and snd.current_alert_type == CHIME_TYPE
  assert sound_list[CHIME_TYPE] == ('pv5_maneuver_ding.wav', 1, 1.0)
  assert sound_list[AudibleAlert.prompt][:2] == ('prompt.wav', 1)
  snd.current_sound_frame = 50
  snd.update_lane_change_audio(messages, NS + 50_000_000)
  assert snd.current_sound_frame == 50
  snd.update_manual_bsd_audio(state, True)
  assert snd.current_alert_type == snd.manual_bsd_type and snd.current_sound_frame == 0


def test_soundd_rejects_expired_wire_pulse():
  snd = sound_fixture()
  event = log.Event.new_message()
  state = event.init('selfdriveState')
  state.active, state.pv5LaneChangeChimeMonoTime = True, NS
  with log.Event.from_bytes(event.to_bytes()) as packet:
    snd.update_lane_change_audio(Messages(selfdriveState=packet.selfdriveState), NS + 201_000_000)
  assert snd.current_alert == AudibleAlert.none


def test_soundd_repeats_while_previous_pulse_still_owns_audio():
  snd = sound_fixture()
  messages = Messages(selfdriveState=sound_state())
  snd.update_lane_change_audio(messages, NS)
  snd.current_sound_frame = 50
  messages['selfdriveState'].pv5LaneChangeChimeMonoTime += 1_200_000_000
  snd.update_lane_change_audio(messages, NS + 1_200_000_000)
  assert snd.current_alert_type == CHIME_TYPE and snd.current_sound_frame == 0
  snd.current_sound_frame = 25
  snd.update_lane_change_audio(messages, NS + 1_250_000_000)
  assert snd.current_sound_frame == 25


@pytest.mark.parametrize('kind', ['critical', 'driver_attention', 'countdown', 'bsd'])
def test_soundd_consumes_preempted_edge_without_later_playback(kind):
  snd = sound_fixture()
  state = sound_state()
  if kind == 'critical':
    state.alertType, state.alertStatus = 'pv5SccDecelSilent/warning', 'critical'
  elif kind == 'driver_attention':
    snd.current_alert = AudibleAlert.prompt
  elif kind == 'countdown':
    snd.current_alert = AudibleAlert.audio1
  else:
    snd.manual_bsd.eligible = True
  messages = Messages(selfdriveState=state)
  snd.update_lane_change_audio(messages, NS)
  assert snd.current_alert_type != CHIME_TYPE
  assert snd._lane_change_chime_start == NS
  state.alertStatus, state.alertType = 'normal', ''
  snd.current_alert = AudibleAlert.none
  snd.manual_bsd.eligible = False
  snd.update_lane_change_audio(messages, NS + 50_000_000)
  assert snd.current_alert == AudibleAlert.none


@pytest.mark.parametrize('side', ['left', 'right'])
@pytest.mark.parametrize('maneuver', ['turn', 'lane', 'predicted'])
def test_active_maneuver_repeats_with_fresh_frames_and_stops_on_completion(inputs, side, maneuver):
  _, model, control = inputs
  chime = LaneChangeChime()
  if maneuver == 'predicted':
    set_prediction(model, control, side)
    first_ms = 200
  else:
    model.meta.laneChangeDirection = side
    model.meta.desire = ('turn' if maneuver == 'turn' else 'laneChange') + side.capitalize()
    model.meta.laneChangeState = 'off' if maneuver == 'turn' else 'laneChangeStarting'
    first_ms = 0

  turn_side = side if maneuver == 'turn' else None
  for ms in range(0, 3_851, 50):
    latest_pulse_ms = first_ms + ((ms - first_ms) // 1200) * 1200
    expected = NS + latest_pulse_ms * 1_000_000 if ms >= first_ms else 0
    assert tick(chime, inputs, ms, turn_side=turn_side) == expected
  model.meta.laneChangeDirection = model.meta.desire = 'none'
  model.meta.laneChangeState, model.meta.desireState = 'off', []
  assert tick(chime, inputs, 3_900) == 0


@pytest.mark.parametrize('side', ['left', 'right'])
@pytest.mark.parametrize('neutral_desire', [False, True])
def test_lane_change_finishes_before_a_held_signal_can_start_another_cue(inputs, side, neutral_desire):
  cs, model, _ = inputs
  chime = LaneChangeChime()
  blinker = f'{side}Blinker'
  setattr(cs, blinker, True)
  meta = model.meta
  meta.laneChangeState, meta.laneChangeDirection = 'laneChangeStarting', side
  meta.desire = f'laneChange{side.capitalize()}'
  state = log.SelfdriveState.new_message(active=True, alertType=ACTIVE_EVENT)

  for ms in range(0, 2_451, 50):
    if ms == 1_800:
      meta.laneChangeState = 'laneChangeFinishing'
    if neutral_desire and ms == 2_200:
      meta.desire = 'none'
    assert tick(chime, inputs, ms, state=state) == NS + (ms // 1200) * 1_200_000_000

  # DesireHelper clears direction on entry into preLaneChange, then a held
  # signal can acquire that direction again without starting another change.
  meta.laneChangeState, meta.laneChangeDirection, meta.desire = 'preLaneChange', 'none', 'none'
  assert tick(chime, inputs, 2_500, state=state) == 0
  meta.laneChangeDirection, meta.laneChangeWaitReason = side, 'steeringTorqueRequired'
  setattr(meta, f'laneChangeAvailable{side.capitalize()}', True)
  state.alertType = f'preLaneChange{side.capitalize()}/warning'
  for ms in range(2_550, 3_901, 50):
    assert tick(chime, inputs, ms, state=state) == 0

  meta.laneChangeState, meta.desire = 'laneChangeStarting', f'laneChange{side.capitalize()}'
  state.alertType = ACTIVE_EVENT
  assert tick(chime, inputs, 3_950, state=state) == NS + 3_950_000_000


@pytest.mark.parametrize('side', ['left', 'right'])
@pytest.mark.parametrize('fault', ['invalid', 'gap_at_completion', 'gap_after_completion'])
@pytest.mark.parametrize('next_request', ['release', 'reverse', 'committed'])
def test_held_signal_stays_silent_after_unreliable_completion_samples(inputs, side, fault, next_request):
  cs, model, _ = inputs
  chime = LaneChangeChime()
  opposite = 'right' if side == 'left' else 'left'
  lamp = f'{side}Blinker'
  setattr(cs, lamp, True)
  meta = model.meta
  meta.laneChangeState, meta.laneChangeDirection = 'laneChangeStarting', side
  meta.desire = f'laneChange{side.capitalize()}'
  assert tick(chime, inputs, 0) == NS
  meta.laneChangeState, meta.desire = 'laneChangeFinishing', 'none'
  assert tick(chime, inputs, 50) == NS
  meta.laneChangeState, meta.laneChangeWaitReason = 'preLaneChange', 'steeringTorqueRequired'
  setattr(meta, f'laneChangeAvailable{side.capitalize()}', True)
  wait = log.SelfdriveState.new_message(active=True, alertType=f'preLaneChange{side.capitalize()}/warning')

  if fault != 'gap_at_completion':
    assert tick(chime, inputs, 100, state=wait) == 0
  if fault == 'invalid':
    # Bad data may appear to show the driver releasing the lamp.
    setattr(cs, lamp, False)
    assert tick(chime, inputs, 150, valid=False, state=wait) == 0
    setattr(cs, lamp, True)
  # Long enough to expose a new pulse even if the repeat limit still applies.
  for ms in range(175 if fault == 'invalid' else 300, 1_500, 50):
    assert tick(chime, inputs, ms, state=wait) == 0

  if next_request == 'committed':
    meta.laneChangeState, meta.desire = 'laneChangeStarting', f'laneChange{side.capitalize()}'
    assert tick(chime, inputs, 1_500) == NS + 1_500_000_000
    return
  setattr(cs, lamp, False)
  if next_request == 'release':
    # A fresh release rearms the same direction for a new driver request.
    meta.laneChangeState, meta.laneChangeDirection = 'off', 'none'
    assert tick(chime, inputs, 1_500) == 0
    setattr(cs, lamp, True)
    meta.laneChangeState, meta.laneChangeDirection = 'preLaneChange', side
    assert tick(chime, inputs, 1_550, state=wait) == NS + 1_550_000_000
  else:
    setattr(cs, f'{opposite}Blinker', True)
    setattr(meta, f'laneChangeAvailable{opposite.capitalize()}', True)
    meta.laneChangeDirection = opposite
    wait.alertType = f'preLaneChange{opposite.capitalize()}/warning'
    assert tick(chime, inputs, 1_500, state=wait) == NS + 1_500_000_000


@pytest.mark.parametrize('side', ['left', 'right'])
@pytest.mark.parametrize('fault', ['invalid', 'gap'])
def test_held_signal_suppression_does_not_restore_old_neutral_finishing_evidence(inputs, side, fault):
  cs, model, _ = inputs
  chime = LaneChangeChime()
  setattr(cs, f'{side}Blinker', True)
  meta = model.meta
  meta.laneChangeState, meta.laneChangeDirection = 'laneChangeStarting', side
  meta.desire = f'laneChange{side.capitalize()}'
  assert tick(chime, inputs, 0) == NS
  meta.laneChangeState, meta.desire = 'laneChangeFinishing', 'none'
  assert tick(chime, inputs, 50) == NS
  if fault == 'invalid':
    assert tick(chime, inputs, 100, valid=False) == 0
  for ms in range(150 if fault == 'invalid' else 250, 1_500, 50):
    assert tick(chime, inputs, ms) == 0


@pytest.mark.parametrize('cancel', ['warning', 'bsd', 'stale', 'ineligible', 'direction_changed', 'off', 'turn_desire'])
def test_lane_change_finishing_cancels_when_ongoing_evidence_is_lost(inputs, cancel):
  cs, model, control = inputs
  chime = LaneChangeChime()
  meta = model.meta
  meta.laneChangeState, meta.laneChangeDirection, meta.desire = 'laneChangeStarting', 'left', 'laneChangeLeft'
  assert tick(chime, inputs, 0) == NS
  meta.laneChangeState, meta.desire = 'laneChangeFinishing', 'none'
  assert tick(chime, inputs, 50) == NS

  if cancel == 'bsd':
    cs.pv5OemBlindspotLeft = True
  if cancel == 'ineligible':
    control.latActive = False
  if cancel == 'direction_changed':
    meta.laneChangeDirection = 'right'
  if cancel == 'off':
    meta.laneChangeState = 'off'
  if cancel == 'turn_desire':
    meta.desire = 'turnLeft'
  assert tick(chime, inputs, 250 if cancel == 'stale' else 100,
              stamp_ms=50 if cancel == 'stale' else None, quiet=cancel != 'warning') == 0
  if cancel in ('stale', 'ineligible'):
    control.latActive = True
    assert tick(chime, inputs, 300) == 0


@pytest.mark.parametrize('cancel', ['warning', 'bsd', 'stale', 'standstill'])
def test_turn_cue_stops_during_interruption(inputs, cancel):
  cs, model, _ = inputs
  model.meta.laneChangeDirection, model.meta.desire = 'left', 'turnLeft'
  chime = LaneChangeChime()
  assert tick(chime, inputs, 0, turn_side='left') == NS
  if cancel == 'bsd':
    cs.pv5OemBlindspotLeft = True
  if cancel == 'standstill':
    cs.vEgo = 0
  now_ms = 200 if cancel == 'stale' else 50
  assert tick(chime, inputs, now_ms, quiet=cancel != 'warning', stamp_ms=0 if cancel == 'stale' else None, turn_side='left') == 0


def test_curve_and_raw_turn_prediction_do_not_chime(inputs):
  _, model, control = inputs
  chime = LaneChangeChime()
  set_prediction(model, control, 'left')
  model.meta.desireState = [0.05, 0.87, 0.02, 0.04, 0.02]
  for ms in range(0, 2_000, 50):
    assert tick(chime, inputs, ms) == 0


@pytest.mark.parametrize('reason,available,expected', [
  ('checkingLaneChange', True, NS), ('signalDelay', True, NS),
  ('checkingLaneChange', False, 0), ('laneSensorsUnavailable', True, 0),
  ('adjacentVehicleHold', True, 0), ('blindspotHold', True, 0), ('', True, 0),
])
def test_manual_wait_requires_a_clear_available_side(inputs, reason, available, expected):
  cs, model, _ = inputs
  cs.leftBlinker = True
  model.meta.laneChangeState, model.meta.laneChangeDirection = 'preLaneChange', 'left'
  model.meta.laneChangeWaitReason, model.meta.laneChangeAvailableLeft = reason, available
  state = log.SelfdriveState.new_message(active=True, alertType='preLaneChangeLeft/warning')
  assert tick(LaneChangeChime(), inputs, 0, state=state) == expected


def test_previous_auto_signal_kind_does_not_mute_a_new_manual_request(inputs):
  cs, model, _ = inputs
  cs.rightBlinker = True
  meta = model.meta
  meta.laneChangeState, meta.laneChangeDirection = 'preLaneChange', 'right'
  meta.laneChangeWaitReason, meta.laneChangeAvailableRight = 'signalDelay', True
  meta.autoTurnSignalLaneChange, meta.autoTurnSignal = True, 'none'
  assert tick(LaneChangeChime(), inputs, 0) == NS


def test_confirmed_model_maneuver_keeps_chiming_through_its_own_lamp(inputs):
  car_state, model, control = inputs
  set_prediction(model, control, 'left')
  chime = LaneChangeChime()
  for ms in range(0, 201, 50):
    start = tick(chime, inputs, ms)
  assert start == NS + 200_000_000
  model.meta.observedIndicator = 'left'
  model.meta.observedIndicatorMonoTime = start
  model.meta.observedIndicatorSource = 'model_desire'
  model.meta.desireState = []
  car_state.leftBlinker = True
  for ms in range(250, 1450, 50):
    start = tick(chime, inputs, ms)
  assert start == NS + 1_400_000_000
  # An observer alone cannot initiate a cue, and its completion ends the old cue.
  assert tick(LaneChangeChime(), inputs, 1400) == 0
  model.meta.observedIndicator, model.meta.observedIndicatorSource = 'none', 'completed'
  assert tick(chime, inputs, 1450) == 0


@pytest.mark.parametrize('side', ['left', 'right'])
@pytest.mark.parametrize('case', ['matched', 'wrong_way', 'no_route', 'curve', 'low_score'])
def test_self_directed_turn_requires_a_matching_intersection_and_plan(inputs, side, case):
  _, model, _ = inputs
  sign = -1 if side == 'left' else 1
  model.meta.desireState = [0.1, .8 if side == 'left' else .05, .8 if side == 'right' else .05, 0., 0.]
  model.position.t = model.orientation.t = [0., .5, 3.]
  model.position.y = [0., 0., 4. * sign]
  model.orientation.z = [0., 0., .75 * sign]
  if case == 'curve':
    model.orientation.z = [0., 0., .15 * sign]
  elif case == 'low_score':
    model.meta.desireState = [0.5, .2, .2, .05, .05]
  nav_side = None if case == 'no_route' else side
  if case == 'wrong_way':
    nav_side = 'left' if side == 'right' else 'right'
  chime = LaneChangeChime()
  for ms in (0, 50, 100, 150):
    assert tick(chime, inputs, ms, turn_side=nav_side) == 0
  assert tick(chime, inputs, 200, turn_side=nav_side) == (NS + 200_000_000 if case == 'matched' else 0)


@pytest.mark.parametrize('kind,modifier,age,distance,expected', [
  ('turn', 'left', 0, 25., 'left'), ('turn', 'right', 0, 25., 'right'),
  ('turn', 'sharp left', 0, 25., 'left'), ('turn', 'sharp right', 0, 25., 'right'),
  ('turn', 'slight left', 0, 25., None), ('turn', 'slight right', 0, 25., None),
  ('turn', 'left', 0, 36., None), ('fork', 'sharp left', 0, 10., None),
  ('on ramp', 'sharp right', 0, 10., None), ('off ramp', 'right', 0, 10., None),
  ('rotary', 'sharp left', 0, 10., None), ('turn', 'left', 1_000_000_000, 25., None),
  ('turn', 'left', -1, 25., None),
])
def test_intersection_direction_uses_near_fresh_selected_instruction(kind, modifier, age, distance, expected):
  sm = Messages(navInstructionCarrot=SimpleNamespace(maneuverType=kind, maneuverDistance=distance,
                                                      maneuverModifier=modifier, pv5VehicleRouteId=0))
  sm.valid = {'navInstructionCarrot': True}
  sm.logMonoTime = {'navInstructionCarrot': 2 * NS - age}
  assert intersection_direction(sm, 2 * NS, 10.) == expected


def test_active_turn_resumes_at_next_pulse_after_alert_without_replaying_old_pulse(inputs):
  _, model, _ = inputs
  model.meta.desire = 'turnRight'
  chime = LaneChangeChime()
  for ms in range(0, 1201, 50):
    result = tick(chime, inputs, ms, turn_side='right', quiet=ms < 500)
    assert result == (NS if ms < 500 else 0)
  for ms in range(1250, 2400, 50):
    assert tick(chime, inputs, ms, turn_side='right') == 0
  assert tick(chime, inputs, 2400, turn_side='right') == NS + 2_400_000_000


@pytest.mark.parametrize('first_callback_delay_ms', [0, 10, 50])
@pytest.mark.parametrize('maneuver', ['turn', 'lane'])
def test_active_maneuver_renders_four_single_dings_with_800_ms_silence(inputs, first_callback_delay_ms, maneuver):
  _, model, _ = inputs
  model.meta.desire = 'turnRight' if maneuver == 'turn' else 'laneChangeRight'
  turn_side = 'right' if maneuver == 'turn' else None
  if maneuver == 'lane':
    model.meta.laneChangeState, model.meta.laneChangeDirection = 'laneChangeStarting', 'right'
  chime = LaneChangeChime()
  sound = sound_fixture()
  wav = Path(BASEDIR) / 'openpilot/selfdrive/assets/sounds_eng' / sound_list[CHIME_TYPE][0]
  pcm = read_maneuver_ding(str(wav))
  sound.loaded_sounds[CHIME_TYPE] = pcm
  state = sound_state()
  messages = Messages(selfdriveState=state, carrotMan=SimpleNamespace(leftSec=0))
  frames_per_tick = SAMPLE_RATE // 20
  rendered = []
  edges_ms = []

  for ms in range(0, 5_100, 50):
    if ms == 1_800 and maneuver == 'lane':
      model.meta.laneChangeState = 'laneChangeFinishing'
    if ms == 4_050:
      model.meta.laneChangeState, model.meta.desire = 'off', 'none'
      turn_side = None
    now = NS + ms * 1_000_000
    state.pv5LaneChangeChimeMonoTime = tick(chime, inputs, ms, turn_side=turn_side)
    sound.get_audible_alert(messages)
    sound.update_lane_change_audio(messages, now)
    if state.pv5LaneChangeChimeMonoTime == now:
      edges_ms.append(ms)
    # Delay the first audio callback while leaving producer timestamps intact.
    frames = frames_per_tick - (first_callback_delay_ms * SAMPLE_RATE // 1000 if ms == 0 else 0)
    if frames:
      out = np.empty((frames, 1), dtype=np.float32)
      sound.callback(out, frames, None, None)
      rendered.append(out[:, 0])

  samples = np.concatenate(rendered)
  assert edges_ms == [0, 1_200, 2_400, 3_600]
  assert len(pcm) == 19_200
  # A multi-strike clip can have the right total duration and a quiet tail.
  # Check the 10 ms RMS envelope for a single early attack and no reattack.
  envelope = np.sqrt(np.mean(pcm.reshape(-1, 480) ** 2, axis=1))
  peak = np.argmax(envelope)
  assert peak <= 2 and envelope[peak] > 0
  assert np.all(envelope[peak:] <= np.minimum.accumulate(envelope[peak:]) + 0.025 * envelope[peak])
  assert envelope[-1] < 0.01 * envelope[peak]
  for ms in edges_ms:
    start = ms * SAMPLE_RATE // 1000
    end = start + 19_200
    np.testing.assert_array_equal(samples[start:end], pcm)
    gap = samples[end:end + 38_400]
    assert len(gap) == 38_400
    assert not np.any(gap)
