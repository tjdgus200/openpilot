from types import SimpleNamespace

import numpy as np
import pytest

from openpilot.cereal import car, log
from openpilot.selfdrive.selfdrived.pv5_lane_change_alert import (
  ACTIVE_EVENT, CHIME_TYPE, can_play_lane_change_chime, carried_lane_change_wait_direction,
)
from openpilot.selfdrive.selfdrived.pv5_lane_change_chime import LaneChangeChime
from openpilot.selfdrive.ui.soundd import AudibleAlert, Soundd, sound_list


NS = 1_000_000_000


class Messages(dict):
  updated = {'selfdriveState': True}
  valid = {'selfdriveState': True}


@pytest.fixture
def inputs():
  cs = car.CarState.new_message(canValid=True, gearShifter='drive', vEgo=15.)
  model = log.ModelDataV2.new_message()
  control = car.CarControl.new_message(latActive=True)
  return cs, model, control


def tick(chime, inputs, ms, *, valid=True, quiet=True, stamp_ms=None, state=None):
  now = NS + ms * 1_000_000
  stamp = now if stamp_ms is None else NS + stamp_ms * 1_000_000
  if state is None:
    return chime.update(now, *inputs, stamp=stamp, valid=valid, quiet=quiet)
  return chime.update(now, *inputs, stamp=stamp, valid=valid,
                      quiet=can_play_lane_change_chime(state) and state.alertSound == 'none',
                      carried_pre_direction=carried_lane_change_wait_direction(state), active_alert=state.alertType == ACTIVE_EVENT)


@pytest.mark.parametrize('side', ['left', 'right'])
def test_committed_lane_change_after_wait_chimes_once(inputs, side):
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
  assert tick(chime, inputs, 300) == 0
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
    assert tick(chime, inputs, ms, state=state) == 0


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
  assert tick(chime, inputs, 450) == 0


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
  snd.loaded_sounds = {AudibleAlert.prompt: np.ones(100)}
  return snd


@pytest.mark.parametrize('alert_type', ['', 'laneChange/warning'])
def test_soundd_delivers_existing_stock_pcm_once_and_bsd_preempts(alert_type):
  snd = sound_fixture()
  state = sound_state(alertType=alert_type)
  messages = Messages(selfdriveState=state)
  snd.update_lane_change_audio(messages, NS)
  assert snd.current_alert == AudibleAlert.prompt and snd.current_alert_type == CHIME_TYPE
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
