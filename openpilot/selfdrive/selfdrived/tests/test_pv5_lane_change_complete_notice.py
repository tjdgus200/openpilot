from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from openpilot.cereal import car, log
from openpilot.selfdrive.selfdrived.pv5_lane_change_alert import (
  ACTIVE_EVENT, CHIME_TYPE, CHIME_WINDOW_NS, COMPLETE_CUE, COMPLETE_CUE_MS, COMPLETE_EVENT, COMPLETE_HOLD_NS,
  LaneChangeCompleteNotice,
)
from openpilot.selfdrive.ui.soundd import SAMPLE_RATE, AudibleAlert, Soundd, read_maneuver_ding, sound_list


EVENT_NS = 10_000_000_000
TICK_NS = 50_000_000


def complete_meta(direction='left'):
  model = log.ModelDataV2.new_message()
  model.meta.pv5AutoLaneChangeDoneMonoTime = EVENT_NS
  model.meta.pv5AutoLaneChangeDoneDirection = direction
  return model.meta


def publish(notice, meta, *, now=EVENT_NS, stamp=None, valid=True, **state_fields):
  msg = log.Event.new_message(logMonoTime=now, valid=True)
  state = msg.init('selfdriveState')
  state.active = True
  for name, value in state_fields.items():
    setattr(state, name, value)
  notice.update(state, meta, now, now if stamp is None else stamp, valid=valid)
  return msg


@pytest.mark.parametrize('direction', ['left', 'right'])
def test_completion_survives_model_event_retention_but_only_once(direction):
  notice = LaneChangeCompleteNotice(EVENT_NS - 1)
  meta = complete_meta(direction)
  with log.Event.from_bytes(publish(notice, meta, alertType=ACTIVE_EVENT).to_bytes()) as packet:
    state = packet.selfdriveState
    assert state.pv5LaneChangeCompleteMonoTime == EVENT_NS
    assert (state.alertType, str(state.alertSize), str(state.alertStatus), str(state.alertSound)) == (
      COMPLETE_EVENT, 'small', 'normal', 'none',
    )
    assert (state.alertText1, state.alertText2) == ('자동 차선변경 완료', '추가 차선변경 없음')
  meta.pv5AutoLaneChangeDoneMonoTime = 0
  assert publish(notice, meta, now=EVENT_NS + COMPLETE_HOLD_NS - 1).selfdriveState.alertType == COMPLETE_EVENT
  assert publish(notice, meta, now=EVENT_NS + COMPLETE_HOLD_NS).selfdriveState.alertType == ''
  meta.pv5AutoLaneChangeDoneMonoTime = EVENT_NS
  assert publish(notice, meta, now=EVENT_NS + COMPLETE_HOLD_NS + 1).selfdriveState.alertType == ''


@pytest.mark.parametrize('case', ['startup', 'recovery', 'parked', 'invalid', 'old', 'future', 'pending', 'direction', 'legacy', 'turn'])
def test_completion_fails_closed(case):
  notice = LaneChangeCompleteNotice(EVENT_NS if case == 'startup' else EVENT_NS - 1)
  meta = complete_meta('none' if case == 'direction' else 'left')
  now = EVENT_NS - 1 if case == 'future' else EVENT_NS + CHIME_WINDOW_NS + 1 if case == 'old' else EVENT_NS
  if case == 'pending':
    meta.laneChangeState = 'preLaneChange'
    meta.laneChangeWaitReason = 'adjacentVehicleHold'
  if case == 'legacy':
    meta.pv5AutoLaneChangeDoneMonoTime = 0
  if case == 'turn':
    meta.desire = 'turnLeft'
  state = publish(notice, meta, now=now, valid=case != 'invalid', parkedDashcamBlocking=case == 'parked',
                  pv5ParkedResumeMonoTime=EVENT_NS if case == 'recovery' else 0).selfdriveState
  assert not state.alertType and not state.pv5LaneChangeCompleteMonoTime
  if case != 'future':
    meta.laneChangeState = 'off'
    assert not publish(notice, meta, now=now + TICK_NS).selfdriveState.alertType


@pytest.mark.parametrize('preempted_by', ['blocked', 'started', 'new_side'])
def test_completion_covers_retained_torque_wait_but_yields_to_next_maneuver(preempted_by):
  notice = LaneChangeCompleteNotice(EVENT_NS - 1)
  meta = complete_meta()
  meta.laneChangeState = 'preLaneChange'
  meta.laneChangeWaitReason = 'checkingLaneChange'
  # The finish frame may still carry the active maneuver alert or a waiting
  # alert chosen with direction=none. Neither is an active follow-up request.
  assert publish(notice, meta, alertType=ACTIVE_EVENT).selfdriveState.alertType == COMPLETE_EVENT
  meta.laneChangeDirection, meta.laneChangeWaitReason = 'left', 'steeringTorqueRequired'
  assert publish(notice, meta, now=EVENT_NS + TICK_NS, alertType='preLaneChangeLeft/warning').selfdriveState.alertType == COMPLETE_EVENT
  alert = 'preLaneChangeRight/warning'
  if preempted_by == 'blocked':
    meta.laneChangeWaitReason = 'adjacentVehicle'
    alert = 'preLaneChangeLeft/warning'
  elif preempted_by == 'started':
    meta.laneChangeState, alert = 'laneChangeStarting', ACTIVE_EVENT
  else:
    meta.laneChangeDirection = 'right'
  state = publish(notice, meta, now=EVENT_NS + 2 * TICK_NS, alertType=alert).selfdriveState
  assert state.alertType == alert and not state.pv5LaneChangeCompleteMonoTime


@pytest.mark.parametrize('alert,status', [
  ('driverDistracted1/permanent', 'userPrompt'),
  ('driverUnresponsive3/permanent', 'critical'),
  ('fcw/permanent', 'critical'),
  ('pv5SccDecelSilent/warning', 'critical'),
  ('pv5SccDecelInfo/warning', 'normal'),
  ('laneChangeBlocked/warning', 'normal'),
])
@pytest.mark.parametrize('started', [True, False])
def test_completion_yields_to_existing_alert_and_never_reappears(alert, status, started):
  notice = LaneChangeCompleteNotice(EVENT_NS - 1)
  meta = complete_meta()
  if started:
    assert publish(notice, meta).selfdriveState.alertType == COMPLETE_EVENT
  state = publish(notice, meta, now=EVENT_NS + TICK_NS, alertType=alert, alertStatus=status).selfdriveState
  assert state.alertType == alert and not state.pv5LaneChangeCompleteMonoTime
  assert not publish(notice, meta, now=EVENT_NS + 2 * TICK_NS).selfdriveState.alertType


class SoundMessages(dict):
  def __init__(self, state, stamp=EVENT_NS, **car_fields):
    cp = dict(brand='hyundai', carFingerprint='KIA_PV5', passive=False, notCar=False)
    cp.update(car_fields)
    super().__init__(selfdriveState=state, carParams=car.CarParams.new_message(**cp),
                     carrotMan=SimpleNamespace(leftSec=0))
    self.valid = dict.fromkeys(self, True)
    self.updated = dict.fromkeys(self, True)
    self.logMonoTime = {'selfdriveState': stamp}


def sound_engine():
  sound = Soundd.__new__(Soundd)
  sound._lane_change_complete_start = EVENT_NS - 1
  sound.current_alert, sound.current_alert_type = AudibleAlert.none, ''
  sound.current_sound_frame, sound.current_volume, sound.carrot_count_down = 0, 1.0, 0
  sound.manual_bsd = SimpleNamespace(eligible=False)
  asset = Path(__file__).resolve().parents[2] / 'assets' / 'sounds_eng' / sound_list[COMPLETE_CUE][0]
  pcm = read_maneuver_ding(str(asset), COMPLETE_CUE_MS)
  sound.loaded_sounds = {COMPLETE_CUE: pcm, AudibleAlert.warningImmediate: np.array([0.5], dtype=np.float32)}
  sound.critical_gains = {AudibleAlert.warningImmediate: 2.0}
  return sound, pcm


def test_completion_sound_is_single_short_original_cue():
  notice = LaneChangeCompleteNotice(EVENT_NS - 1)
  packet = publish(notice, complete_meta())
  sound, pcm = sound_engine()
  assert len(pcm) == SAMPLE_RATE * COMPLETE_CUE_MS // 1000
  assert 0.3 <= np.max(np.abs(pcm)) <= 0.5
  assert pcm[0] == 0 and pcm[-1] == 0
  messages = SoundMessages(packet.selfdriveState)
  sound.update_lane_change_complete_audio(messages, EVENT_NS)
  device_pcm = sound.get_sound_data(len(pcm) + 2)
  np.testing.assert_array_equal(device_pcm[:-2], pcm)
  np.testing.assert_array_equal(device_pcm[-2:], 0.0)
  sound.update_alert(AudibleAlert.none)
  sound.update_lane_change_complete_audio(messages, EVENT_NS + TICK_NS)
  assert sound.current_alert == AudibleAlert.none


def test_finished_maneuver_cue_yields_to_completion():
  sound, pcm = sound_engine()
  sound.loaded_sounds[CHIME_TYPE] = pcm
  sound.update_alert(CHIME_TYPE, CHIME_TYPE)
  sound.current_sound_frame = 10
  state = publish(LaneChangeCompleteNotice(EVENT_NS - 1), complete_meta(), alertType=ACTIVE_EVENT).selfdriveState
  state.pv5LaneChangeChimeMonoTime = EVENT_NS - TICK_NS
  messages = SoundMessages(state)
  sound.get_audible_alert(messages)
  sound.update_lane_change_complete_audio(messages, EVENT_NS)
  assert sound.current_alert == COMPLETE_CUE and sound.current_sound_frame == 0


@pytest.mark.parametrize('case', ['other_car', 'fake_car', 'passive', 'wrong_brand', 'bad_state', 'muted', 'startup', 'expired', 'bsd'])
def test_completion_audio_gate(case):
  sound, _ = sound_engine()
  state = publish(LaneChangeCompleteNotice(EVENT_NS - 1), complete_meta()).selfdriveState
  car_fields = {
    'other_car': {'carFingerprint': 'KIA_EV6'},
    'fake_car': {'notCar': True},
    'passive': {'passive': True},
    'wrong_brand': {'brand': 'mock'},
  }
  messages = SoundMessages(state, **car_fields.get(case, {}))
  messages.valid['selfdriveState'] = case != 'bad_state'
  if case == 'muted':
    sound.lane_change_chime_gain = 0.0
  if case == 'startup':
    sound._lane_change_complete_start = EVENT_NS
  if case == 'bsd':
    sound.manual_bsd.eligible = True
  sound.update_lane_change_complete_audio(messages, EVENT_NS + (CHIME_WINDOW_NS + 1 if case == 'expired' else 0))
  assert sound.current_alert == AudibleAlert.none


@pytest.mark.parametrize('kind', ['silent_scc', 'fcw', 'stale'])
def test_active_completion_audio_yields_immediately(kind):
  sound, _ = sound_engine()
  ss = publish(LaneChangeCompleteNotice(EVENT_NS - 1), complete_meta()).selfdriveState
  messages = SoundMessages(ss)
  sound.update_lane_change_complete_audio(messages, EVENT_NS)
  assert sound.current_alert == COMPLETE_CUE
  if kind == 'silent_scc':
    ss.alertType, ss.alertStatus = 'pv5SccDecelSilent/warning', 'critical'
    sound.get_audible_alert(messages)
  elif kind == 'fcw':
    ss.alertType, ss.alertStatus, ss.alertSound = 'fcw/permanent', 'critical', 'warningImmediate'
    sound.get_audible_alert(messages)
  else:
    messages.updated['selfdriveState'] = False
  sound.update_lane_change_complete_audio(messages, EVENT_NS + (CHIME_WINDOW_NS + 1 if kind == 'stale' else TICK_NS))
  assert sound.current_alert == (AudibleAlert.warningImmediate if kind == 'fcw' else AudibleAlert.none)
  assert sound.get_sound_data(1)[0] == (1.0 if kind == 'fcw' else 0.0)


@pytest.mark.parametrize('level', [1, 2, 3])
@pytest.mark.parametrize('already_playing', [True, False])
def test_ongoing_steering_warning_suppresses_completion_audio(level, already_playing):
  sound, _ = sound_engine()
  state = publish(LaneChangeCompleteNotice(EVENT_NS - 1), complete_meta()).selfdriveState
  messages = SoundMessages(state)
  now = EVENT_NS
  if already_playing:
    sound.update_lane_change_complete_audio(messages, now)
    assert sound.current_alert == COMPLETE_CUE
    now += TICK_NS
  sound.update_lane_change_complete_audio(messages, now, steering_warning=level)
  assert sound.current_alert == AudibleAlert.none
  sound.update_lane_change_complete_audio(messages, now + TICK_NS)
  assert sound.current_alert == AudibleAlert.none
