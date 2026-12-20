"""Actual PCM loader/playback/profile methods on PC, without speaker/device I/O."""

import ast
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace as NS
import wave

import numpy as np
import pytest

from openpilot.cereal import car, log
from openpilot.common.pv5_lane_departure_alert import (
  MODEL_LDW_ALERT, OEM_LDW_ALERT, OEM_LDW_BSD_CRITICAL_ALERT, oem_ldw_bsd_critical_fresh,
)
from openpilot.common.hud_driving_feedback import wheel_slip_audio_state
from openpilot.selfdrive.selfdrived.pv5_lane_change_alert import (
  CHIME_DURATION_MS, CHIME_REST_MS, CHIME_TYPE, COMPLETE_CUE, COMPLETE_CUE_MS, can_play_lane_change_chime,
)
from openpilot.selfdrive.ui.pv5_manual_bsd import ManualBsd
from openpilot.selfdrive.ui.pv5_sound_assets import OFFICIAL_SOUND_FILES, load_official_sound_pack

ROOT = Path(__file__).resolve().parents[4]
ASSETS = ROOT / 'openpilot/selfdrive/assets/sounds_pv5_official'
A = car.CarControl.HUDControl.AudibleAlert


class UnknownKeyName(Exception):
  pass


def production_class(text=None):
  source = ast.parse(text or (ROOT / 'openpilot/selfdrive/ui/soundd.py').read_text(encoding='utf-8'))
  scope = {
    'np': np,
    'os': os,
    'wave': wave,
    'BASEDIR': str(ROOT),
    'SAMPLE_RATE': 48000,
    'MAX_VOLUME': 1.0,
    'AudibleAlert': A,
    'log': log,
    'SELFDRIVE_STATE_TIMEOUT': 5.0,
    'MODEL_LDW_ALERT': MODEL_LDW_ALERT,
    'OEM_LDW_ALERT': OEM_LDW_ALERT,
    'CHIME_TYPE': CHIME_TYPE,
    'CHIME_DURATION_MS': CHIME_DURATION_MS,
    'CHIME_REST_MS': CHIME_REST_MS,
    'COMPLETE_CUE': COMPLETE_CUE,
    'COMPLETE_CUE_MS': COMPLETE_CUE_MS,
    'can_play_lane_change_chime': can_play_lane_change_chime,
    'OEM_LDW_BSD_CRITICAL_ALERT': OEM_LDW_BSD_CRITICAL_ALERT,
    'oem_ldw_bsd_critical_fresh': oem_ldw_bsd_critical_fresh,
    'time': NS(monotonic=lambda: 100.0),
    'Params': lambda: NS(get_int=lambda *_: 100),
    'UnknownKeyName': UnknownKeyName,
    'cloudlog': NS(error=lambda *_: None, exception=lambda *_: None),
    'load_official_sound_pack': load_official_sound_pack,
    'wheel_slip_audio_state': wheel_slip_audio_state,
  }
  functions = [n for n in source.body if isinstance(n, ast.FunctionDef)]
  exec(compile(ast.Module(body=functions, type_ignores=[]), 'actual-sound-helpers', 'exec'), scope)
  mapping = next(n.value for n in source.body if isinstance(n, ast.AnnAssign) and getattr(n.target, 'id', '') == 'sound_list')
  scope['sound_list'] = eval(compile(ast.Expression(mapping), 'actual-sound-map', 'eval'), scope)
  cls = next(n for n in source.body if isinstance(n, ast.ClassDef) and n.name == 'Soundd')
  methods = {'load_sounds', 'update_sound_profile', 'get_sound_data', 'update_alert', 'get_audible_alert',
             'update_carrot_alert', 'update_language', 'update_manual_bsd_audio', 'update_wheel_slip_audio'}
  cls.body = [n for n in cls.body if isinstance(n, ast.Assign) or isinstance(n, ast.FunctionDef) and n.name in methods]
  exec(compile(ast.Module(body=[cls], type_ignores=[]), 'actual-sound-methods', 'exec'), scope)
  return scope['Soundd']


def engine(language='ko'):
  cls = production_class()
  sound = cls()
  sound.lang = language
  sound.engage_gain = sound._startup_engage_gain = 0.10
  sound.manual_bsd = ManualBsd()
  sound._wheel_slip_episode = 0
  sound.current_alert, sound.current_alert_type = A.none, ''
  sound.current_sound_frame, sound.current_volume, sound.carrot_count_down = 0, 1.0, 100
  sound.load_sounds()
  return sound


class ProfileSM:
  def __init__(self, fingerprint='KIA_PV5', valid=True, not_car=False):
    self.valid = {'carParams': valid}
    self.cp = NS(carFingerprint=fingerprint, notCar=not_car)

  def __getitem__(self, key):
    assert key == 'carParams'
    return self.cp


@pytest.mark.parametrize('name', sorted(set(OFFICIAL_SOUND_FILES.values())))
def test_actual_official_assets_match_pinned_manifest_and_pcm_format(name):
  manifest = json.loads((ASSETS / 'manifest.json').read_text())
  data = (ASSETS / name).read_bytes()
  assert hashlib.sha256(data).hexdigest() == manifest['files'][name]['sha256']
  assert manifest['source_commit'] == '6939d172e85e3b91f16d90cc8de72e8f938cc196'
  with wave.open(str(ASSETS / name)) as wav:
    assert (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) == (1, 2, 48000)
    assert 0 < wav.getnframes() <= 96000


@pytest.mark.parametrize('language', ['ko', 'en', 'zh-CHS'])
@pytest.mark.parametrize(
  'fingerprint,valid,not_car,expected',
  [('KIA_PV5', True, False, True), ('KIA_PV5', False, False, False), ('KIA_PV5', True, True, False), ('OTHER', True, False, False), ('', True, False, False)],
)
def test_actual_profile_selection_and_legacy_fallback(language, fingerprint, valid, not_car, expected):
  sound = engine(language)
  sound.update_sound_profile(ProfileSM(fingerprint, valid, not_car))
  assert sound.pv5_profile == expected
  assert sound.loaded_sounds is (sound.pv5_sounds if expected else sound.legacy_sounds)
  assert sound.critical_gains is (sound.pv5_gains if expected else sound.legacy_gains)
  # These legacy cues remain available for events that explicitly select them.
  for name in ('stopStop', 'systemReady', 'radarCutin', 'audio5', 'trafficSignGreen'):
    alert = getattr(A, name)
    assert sound.pv5_sounds[alert] is sound.legacy_sounds[alert]


@pytest.mark.parametrize('name', ['aeb', 'stockAeb', 'fcw'])
def test_pv5_emergency_stop_publishes_and_plays_generic_critical(name):
  from openpilot.selfdrive.selfdrived.tests.test_pv5_collision_risk_ui import production_ui
  from openpilot.selfdrive.selfdrived.tests.test_pv5_scc_warning import sound_state

  ui = production_ui()
  events = ui.Events()
  events.add(getattr(log.OnroadEvent.EventName, name))
  sound = engine()
  sound.update_sound_profile(ProfileSM())
  alert, = events.create_alerts([ui.ET.PERMANENT], [ProfileSM().cp])
  assert alert.audible_alert == A.warningSoft
  assert alert.alert_status == ui.AlertStatus.critical and alert.alert_size == ui.AlertSize.full
  assert alert.priority == ui.Priority.HIGHEST and alert.duration == 200
  sound.get_audible_alert(sound_state(alert.alert_type, alert.audible_alert))
  with wave.open(str(ASSETS / 'critical.wav')) as wav:
    pcm = np.frombuffer(wav.readframes(wav.getnframes()), dtype=np.int16).astype(np.float32)
  expected = pcm / np.max(np.abs(pcm))
  for _ in range(2):
    np.testing.assert_allclose(sound.get_sound_data(len(pcm)), expected, atol=1e-7)
  for cp in (ProfileSM('OTHER').cp, ProfileSM(not_car=True).cp, None):
    legacy, = events.create_alerts([ui.ET.PERMANENT], [cp])
    assert legacy.audible_alert == A.stopStop


def test_preloaded_arrays_share_aliases_and_switch_only_between_tones(monkeypatch):
  sound = engine()
  assert sound.pv5_sounds[A.engage] is sound.pv5_sounds[A.engage2] is sound.pv5_sounds[A.longEngaged]
  assert sound.pv5_sounds[A.prompt] is sound.pv5_sounds[A.promptRepeat]
  sound.update_alert(A.engage)
  original = sound.loaded_sounds
  sound.update_sound_profile(ProfileSM())
  assert sound.loaded_sounds is original
  sound.get_sound_data(len(sound.loaded_sounds[A.engage]))
  sound.update_alert(A.none)
  assert sound.current_alert == A.none
  monkeypatch.setattr(wave, 'open', lambda *_a, **_k: (_ for _ in ()).throw(AssertionError('No profile-path I/O')))
  for _ in range(1000):
    sound.update_sound_profile(ProfileSM())
  assert sound.pv5_profile and sound.loaded_sounds is sound.pv5_sounds
  sound.update_alert(A.disengage)
  sound.update_sound_profile(ProfileSM('OTHER'))
  assert sound.pv5_profile
  sound.get_sound_data(len(sound.loaded_sounds[A.disengage]))
  sound.update_alert(A.none)
  sound.update_sound_profile(ProfileSM('OTHER'))
  assert not sound.pv5_profile


@pytest.mark.parametrize('name', ['engage', 'disengage', 'refuse', 'prompt'])
def test_actual_new_one_shot_finishes_once(name):
  sound = engine()
  sound.update_sound_profile(ProfileSM())
  alert = getattr(A, name)
  sound.update_alert(alert)
  length = len(sound.loaded_sounds[alert])
  assert np.any(sound.get_sound_data(length))
  assert not np.any(sound.get_sound_data(length))
  sound.update_alert(A.none)
  assert sound.current_alert == A.none


@pytest.mark.parametrize('official', [False, True])
@pytest.mark.parametrize('alert', [A.engage, A.disengage, A.reverseGear])
def test_engage_gain_poll_latches_for_next_play(monkeypatch, official, alert):
  sound = engine()
  sound.pv5_pack_ready = official
  sound.update_sound_profile(ProfileSM())
  assert sound.pv5_profile is official
  sound.current_volume = 0.75
  clips = sound.active_sound_pack
  pcm = clips[0][alert]
  frame = len(pcm) // 2
  now, setting = 100.0, None
  reads = []

  def get(key, *, return_default=False):
    if key == 'SoundVolumeAdjustEngage':
      assert return_default
      reads.append(now)
      return setting
    return {'SoundLanguageSetting': sound.lang, 'Pv5ManualBsdSound': False, 'Pv5LaneChangeChimeVolume': 100}[key]

  sound.params = NS(get=get)
  sound.next_language_check_time = 0.0
  monkeypatch.setattr(sound.update_language.__globals__['time'], 'monotonic', lambda: now)
  monkeypatch.setattr(wave, 'open', lambda *_a, **_k: pytest.fail('Gain change attempted WAV I/O'))

  sound.update_language()
  sound.update_alert(alert)
  original = pcm * 0.10 * sound.current_volume
  np.testing.assert_array_equal(sound.get_sound_data(frame), original[:frame])

  setting, now = 0, 100.5
  sound.update_language()
  assert reads == [100.0]
  now = 101.0
  sound.update_language()
  assert reads == [100.0, 101.0]
  sound.update_alert(alert)  # Repeated publication does not restart the clip.
  np.testing.assert_array_equal(sound.get_sound_data(len(pcm) - frame), original[frame:])

  sound.update_alert(A.none)
  sound.update_alert(alert)
  np.testing.assert_array_equal(sound.get_sound_data(frame), np.zeros(frame))
  setting, now = 70, 102.0
  sound.update_language()
  np.testing.assert_array_equal(sound.get_sound_data(len(pcm) - frame), np.zeros(len(pcm) - frame))

  sound.update_alert(A.none)
  sound.update_alert(alert)
  np.testing.assert_array_equal(sound.get_sound_data(len(pcm)), pcm * 0.70 * sound.current_volume)
  sound.update_alert(A.engage2)
  other_pcm = clips[0][A.engage2]
  np.testing.assert_array_equal(sound.get_sound_data(len(other_pcm)), other_pcm * sound.current_volume)
  assert sound.active_sound_pack is clips


@pytest.mark.parametrize('profile', [ProfileSM('', False), ProfileSM(not_car=True), ProfileSM('OTHER')])
@pytest.mark.parametrize('startup', [0.0, 0.35])
def test_non_pv5_keeps_startup_gain_for_normal_and_critical_engage(profile, startup):
  sound = production_class()()
  sound.manual_bsd = ManualBsd()
  sound.lang = 'ko'
  sound.next_language_check_time = 0.0
  sound.engage_gain = sound._startup_engage_gain = startup
  sound.current_alert, sound.current_alert_type = A.none, ''
  sound.current_sound_frame, sound.current_volume = 0, 0.75
  sound.pv5_profile, sound.pv5_pack_ready = False, True
  pcm = np.array([-0.5, 0.25], dtype=np.float32)
  sound.loaded_sounds = {A.engage: pcm}
  sound.critical_gains = {A.engage: 1.0 / np.max(np.abs(pcm))}

  def get(key, *, return_default=False):
    assert key != 'SoundVolumeAdjustEngage'
    return {'SoundLanguageSetting': sound.lang, 'Pv5ManualBsdSound': False, 'Pv5LaneChangeChimeVolume': 100}[key]

  sound.params = NS(get=get)
  sound.update_sound_profile(profile)
  sound.update_language()
  sound.update_alert(A.engage)
  np.testing.assert_array_equal(sound.get_sound_data(len(pcm)), pcm * startup * sound.current_volume)
  sound.update_alert(A.engage, critical=True)
  expected = pcm / np.max(np.abs(pcm)) if startup else np.zeros_like(pcm)
  np.testing.assert_array_equal(sound.get_sound_data(len(pcm)), expected)


@pytest.mark.parametrize('name', ['promptRepeat', 'promptDistracted', 'warningSoft', 'warningImmediate'])
def test_actual_new_repeating_pcm_and_critical_gain(name):
  sound = engine()
  sound.update_sound_profile(ProfileSM())
  alert = getattr(A, name)
  sound.update_alert(alert, 'driverDistracted3/permanent' if name == 'warningImmediate' else '', critical=True)
  sound.current_volume = 0.0
  length = len(sound.loaded_sounds[alert])
  first = sound.get_sound_data(length)
  np.testing.assert_array_equal(first, sound.get_sound_data(length))
  assert np.max(np.abs(first)) == pytest.approx(1.0)


@pytest.mark.parametrize('failure', [OSError, EOFError, ValueError, MemoryError, wave.Error])
def test_new_pack_failure_keeps_existing_warning_pack(failure):
  sound = engine()
  scope = sound.load_sounds.__globals__

  def fail(*_):
    raise failure('injected pack failure')

  scope['load_official_sound_pack'] = fail
  sound.load_sounds()
  sound.update_sound_profile(ProfileSM())
  assert not sound.pv5_pack_ready and not sound.pv5_profile
  assert sound.loaded_sounds is sound.legacy_sounds
  sound.update_alert(A.warningImmediate, 'driverUnresponsive3/permanent', critical=True)
  assert np.any(sound.get_sound_data(len(sound.loaded_sounds[A.warningImmediate])))


def test_new_pcm_preserves_scc_one_shot_and_silent_red_priority():
  from openpilot.selfdrive.selfdrived.tests.test_pv5_scc_warning import sound_state

  sound = engine()
  sound.update_sound_profile(ProfileSM())
  pulse = sound_state('pv5SccDecel/warning', A.prompt)
  sound.get_audible_alert(pulse)
  length = len(sound.loaded_sounds[A.prompt])
  assert np.any(sound.get_sound_data(length))
  sound.get_audible_alert(pulse)
  assert not np.any(sound.get_sound_data(length))
  quiet = sound_state('pv5SccDecelSilent/warning')
  quiet['carrotMan'].leftSec = 10
  sound.get_audible_alert(quiet)
  assert not np.any(sound.get_sound_data(length))
  sound.get_audible_alert(pulse)
  assert np.any(sound.get_sound_data(length))


def test_callback_uses_matching_preloaded_pcm_and_gain_snapshot():
  sound = engine()
  sound.update_sound_profile(ProfileSM())
  sound.update_alert(A.warningImmediate, 'driverUnresponsive3/permanent', critical=True)
  pack = sound.active_sound_pack
  # Simulate legacy compatibility attributes being staged for the next pack.
  sound.loaded_sounds, sound.critical_gains = sound.legacy_sounds, sound.legacy_gains
  expected = pack[0][A.warningImmediate] * pack[1][A.warningImmediate]
  np.testing.assert_array_equal(sound.get_sound_data(len(expected)), expected)


@pytest.mark.parametrize('kind', ['header', 'stereo', 'empty', 'truncated'])
def test_real_malformed_wave_is_rejected(tmp_path, kind):
  file = tmp_path / 'engage.wav'
  if kind == 'header':
    file.write_bytes(b'invalid WAV')
  else:
    with wave.open(str(file), 'wb') as wav:
      wav.setnchannels(2 if kind == 'stereo' else 1)
      wav.setsampwidth(2)
      wav.setframerate(48000)
      wav.writeframes(b'' if kind == 'empty' else b'\x01\x00' * 20)
    if kind == 'truncated':
      file.write_bytes(file.read_bytes()[:-10])
  cls = production_class()
  with pytest.raises((ValueError, EOFError, wave.Error)):
    load_official_sound_pack(tmp_path, cls.load_sounds.__globals__['sound_list'], A, {}, {})


def test_manual_bsd_one_shot_private_gain_and_existing_alert_priority():
  sound = engine()
  sound.update_sound_profile(ProfileSM())
  sound.manual_bsd = NS(gain=0.25, eligible=True)
  state = NS(alertSound=NS(raw=A.none), alertType='', alertStatus=log.SelfdriveState.AlertStatus.normal)
  sound.update_manual_bsd_audio(state, True)
  assert sound.current_alert == A.prompt
  with wave.open(str(ASSETS / 'warning.wav')) as wav:
    expected = np.frombuffer(wav.readframes(wav.getnframes()), dtype=np.int16) * (0.25 / 32768)
  np.testing.assert_array_equal(sound.get_sound_data(len(expected) + 2), np.append(expected, [0, 0]))
  sound.update_alert(A.warningImmediate, critical=True)
  sound.update_manual_bsd_audio(state, True)
  assert sound.current_alert == A.warningImmediate
  sound.update_alert(A.none)
  sound.current_sound_frame = len(sound.loaded_sounds[A.warningImmediate])
  sound.update_alert(A.none)
  state.alertStatus = log.SelfdriveState.AlertStatus.critical
  sound.update_manual_bsd_audio(state, True)
  assert sound.current_alert == A.none


class WheelSlipMessages(dict):
  def __init__(self):
    super().__init__(
      carParams=NS(carFingerprint='KIA_PV5', notCar=False),
      carState=NS(canValid=True, canTimeout=False, gearShifter='drive', pv5WheelSlipActive=True, pv5WheelSlipEpisode=1),
      selfdriveState=NS(enabled=False, alertStatus=log.SelfdriveState.AlertStatus.normal, alertType='', alertSound=NS(raw=A.none)),
      carrotMan=NS(leftSec=100),
    )
    self.valid = self.alive = dict.fromkeys(self, True)
    self.updated = dict.fromkeys(self, True)
    self.recv_time = dict.fromkeys(self, 100.)
    self.logMonoTime = dict.fromkeys(self, 100_000_000_000)


def test_wheel_slip_prompt_uses_one_shot_and_normal_pcm_gain_per_episode():
  sound, sm = engine(), WheelSlipMessages()
  sound.update_sound_profile(sm)
  sound.current_volume = .42
  sound.update_wheel_slip_audio(sm, 100.)
  assert (sound.current_alert, sound.current_alert_type, sound.current_alert_critical) == (A.prompt, sound.wheel_slip_type, False)
  pcm = sound.loaded_sounds[A.prompt]
  np.testing.assert_allclose(sound.get_sound_data(len(pcm)), .42 * pcm)
  np.testing.assert_array_equal(sound.get_sound_data(100), np.zeros(100))
  sound.get_audible_alert(sm)
  cs = sm['carState']
  for active, valid in [(True, True), (False, True), (True, False), (True, True)]:
    cs.pv5WheelSlipActive, sm.valid['carState'] = active, valid
    sound.update_wheel_slip_audio(sm, 100.)
    assert sound.current_alert == A.none
  cs.pv5WheelSlipEpisode = 2
  sound.update_wheel_slip_audio(sm, 100.)
  assert sound.current_alert == A.prompt


@pytest.mark.parametrize('condition', ['critical', 'driverPrompt', 'bsd', 'stateStale'])
def test_wheel_slip_does_not_queue_under_other_alerts(condition):
  sound, sm = engine(), WheelSlipMessages()
  sound.update_sound_profile(sm)
  state = sm['selfdriveState']
  if condition == 'critical':
    state.alertStatus = log.SelfdriveState.AlertStatus.critical
  elif condition == 'driverPrompt':
    state.alertStatus = log.SelfdriveState.AlertStatus.userPrompt
  elif condition == 'bsd':
    sound.update_alert(A.prompt, sound.manual_bsd_type)
  else:
    sm.logMonoTime['selfdriveState'] -= 400_000_000
  sound.update_wheel_slip_audio(sm, 100.)
  assert sound.current_alert_type != sound.wheel_slip_type
  state.alertStatus = log.SelfdriveState.AlertStatus.normal
  sm.logMonoTime['selfdriveState'] = 100_000_000_000
  if sound.current_alert_type == sound.manual_bsd_type:
    sound.current_sound_frame = len(sound.loaded_sounds[A.prompt])
    sound.get_audible_alert(sm)
  sound.update_wheel_slip_audio(sm, 100.)
  assert sound.current_alert == A.none


@pytest.mark.parametrize('status,alert,alert_type', [
  (log.SelfdriveState.AlertStatus.critical, A.warningImmediate, 'fcw/permanent'),
  (log.SelfdriveState.AlertStatus.userPrompt, A.promptDistracted, 'driverDistracted2/permanent'),
  (log.SelfdriveState.AlertStatus.userPrompt, A.prompt, 'generic/warning'),
])
def test_existing_vehicle_audio_immediately_preempts_wheel_slip(status, alert, alert_type):
  sound, sm = engine(), WheelSlipMessages()
  sound.update_sound_profile(sm)
  sound.update_wheel_slip_audio(sm, 100.)
  assert sound.current_alert_type == sound.wheel_slip_type
  sound.get_sound_data(200)
  state = sm['selfdriveState']
  state.alertStatus, state.alertType, state.alertSound.raw = status, alert_type, alert
  sound.get_audible_alert(sm)
  sound.update_wheel_slip_audio(sm, 100.)
  assert (sound.current_alert, sound.current_alert_type, sound.current_sound_frame) == (alert, alert_type, 0)


@pytest.mark.parametrize('reason', ['silentSCC', 'silentDM', 'bsd'])
def test_wheel_slip_yields_during_playback_to_silent_alerts_or_bsd(reason):
  sound, sm = engine(), WheelSlipMessages()
  sound.update_sound_profile(sm)
  sound.update_wheel_slip_audio(sm, 100.)
  assert sound.current_alert_type == sound.wheel_slip_type
  sound.get_sound_data(200)
  state = sm['selfdriveState']
  if reason == 'bsd':
    sound.update_manual_bsd_audio(state, True)
    assert sound.current_alert_type == sound.manual_bsd_type
  else:
    state.alertType = 'pv5SccDecelSilent/warning' if reason == 'silentSCC' else 'driverDistracted1/permanent'
    state.alertStatus = log.SelfdriveState.AlertStatus.critical if reason == 'silentSCC' else log.SelfdriveState.AlertStatus.userPrompt
    sound.get_audible_alert(sm)
    assert sound.current_alert == A.none
  assert sound.current_alert_type != sound.wheel_slip_type


@pytest.mark.parametrize('fingerprint,not_car,audible', [
  ('KIA_PV5', False, A.none), ('KIA_PV5', True, A.bsdWarning), ('OTHER', False, A.bsdWarning),
])
def test_lane_change_blocked_uses_dedicated_oem_bsd_audio_on_real_pv5(fingerprint, not_car, audible):
  from openpilot.selfdrive.selfdrived.tests.test_pv5_collision_risk_ui import production_ui

  ui = production_ui()
  events = ui.Events()
  events.add(log.OnroadEvent.EventName.laneChangeBlocked)
  alert, = events.create_alerts([ui.ET.WARNING], [NS(carFingerprint=fingerprint, notCar=not_car)])
  assert (alert.alert_type, alert.alert_text_1, alert.audible_alert) == ('laneChangeBlocked/warning', 'Car Detected in Blindspot', audible)


def test_other_prompt_restarts_shared_tone_when_preempting_bsd():
  sound = production_class()()
  sound.manual_bsd = ManualBsd()
  sound.manual_bsd.eligible = True
  sound.current_alert, sound.current_alert_type = A.none, ''
  sound.current_sound_frame, sound.current_volume, sound.carrot_count_down = 0, 1.0, 100
  bsd_pcm = np.array([0.25, 0.5, 0.75], dtype=np.float32)
  sound.loaded_sounds = {A.prompt: bsd_pcm, A.warningImmediate: bsd_pcm}
  state = NS(alertSound=NS(raw=A.none), alertType='laneChangeBlocked/warning', alertStatus=log.SelfdriveState.AlertStatus.userPrompt)
  sound.update_manual_bsd_audio(state, True)
  np.testing.assert_allclose(sound.get_sound_data(1), bsd_pcm[:1] * 0.5)

  class SM(dict):
    updated = {'selfdriveState': True, 'carrotMan': False}

  sm = SM(selfdriveState=state, carrotMan=NS(leftSec=100))
  state.alertSound.raw = A.prompt
  state.alertType = 'generic/warning'
  sound.get_audible_alert(sm)
  sound.update_manual_bsd_audio(state, False)
  assert sound.current_alert_type == state.alertType
  assert sound.current_sound_frame == 0
  np.testing.assert_allclose(sound.get_sound_data(3), bsd_pcm)

  state.alertType = 'driverUnresponsive3/permanent'
  state.alertSound.raw = A.warningImmediate
  state.alertStatus = log.SelfdriveState.AlertStatus.critical
  sound.get_audible_alert(sm)
  sound.update_manual_bsd_audio(state, True)
  assert sound.current_alert == A.warningImmediate


@pytest.mark.parametrize('saved,expected', [(None, True), (False, False), (True, True)])
def test_turn_signal_warning_uses_native_default_and_honors_saved_off(saved, expected):
  sound = production_class()()
  sound.manual_bsd = ManualBsd()
  sound.lang = 'ko'
  sound.next_language_check_time = 0.0
  catalog = json.loads((ROOT / 'openpilot/selfdrive/carrot_settings.json').read_text(encoding='utf-8'))
  param_default = next(p['default'] for p in catalog['params'] if p['name'] == 'Pv5ManualBsdSound')
  native = (ROOT / 'openpilot/common/params_keys.h').read_text(encoding='utf-8')
  assert f'{{"Pv5ManualBsdSound", {{PERSISTENT, BOOL, "{param_default}"}}}}' in native

  def get(key, *, return_default=False):
    if key == 'Pv5ManualBsdSound':
      assert return_default
      return bool(param_default) if saved is None else saved
    if key == 'Pv5ManualBsdVolume':
      assert return_default
      return 0
    return 'ko'

  sound.params = NS(get=get)
  sound.update_language()
  assert sound.manual_bsd.enabled is expected
  assert sound.manual_bsd.gain == (0.0 if expected else 0.5)


@pytest.mark.parametrize('master', [0.0, 0.75, 1.0, 2.0])
@pytest.mark.parametrize('volume', [0, 10, 50, 75, 100, 150, 200, 201, -1])
@pytest.mark.parametrize('cue', ['ding', 'bsd'])
def test_pv5_chime_gain_applies_only_to_its_pcm_and_bounds_boost(master, volume, cue):
  sound = production_class()()
  sound.manual_bsd = ManualBsd()
  sound.lang = 'ko'
  sound.next_language_check_time = 0.0
  sound.current_alert, sound.current_alert_type = A.none, ''
  sound.current_sound_frame, sound.current_volume = 0, master
  samples = np.array([-0.9, -0.25, 0.25, 0.9], dtype=np.float32)
  sound.loaded_sounds = {A.prompt: samples, CHIME_TYPE: samples}
  settings = {
    'Pv5ManualBsdSound': True, 'SoundLanguageSetting': 'ko', 'SoundVolumeAdjustEngage': 10,
    'Pv5ManualBsdVolume': volume if cue == 'bsd' else 50,
    'Pv5LaneChangeChimeVolume': volume if cue == 'ding' else 100,
  }
  sound.params = NS(get=lambda key, *, return_default: settings[key])
  sound.update_language()
  expected_gain = min(200, max(0, volume)) / 100.0
  assert sound.manual_bsd.gain == (expected_gain if cue == 'bsd' else 0.5)
  assert sound.lane_change_chime_gain == (expected_gain if cue == 'ding' else 1.0)

  if cue == 'ding':
    sound.update_alert(CHIME_TYPE, CHIME_TYPE)
  else:
    sound.update_alert(A.prompt, sound.manual_bsd_type)
  expected = np.clip(samples * master * expected_gain, -1, 1)
  np.testing.assert_array_equal(sound.get_sound_data(len(samples)), expected)

  sound.update_alert(A.prompt, 'generic/warning')
  np.testing.assert_array_equal(sound.get_sound_data(len(samples)), samples * master)


def test_pv5_ding_clips_float32_roundoff_at_full_scale():
  sound = production_class()()
  sound.current_alert = sound.current_alert_type = CHIME_TYPE
  sound.current_sound_frame = 0
  sound.current_volume = 1.0 / 0.91
  sound.lane_change_chime_gain = 0.91
  samples = np.array([-1.0], dtype=np.float32)
  sound.loaded_sounds = {CHIME_TYPE: samples}
  np.testing.assert_array_equal(sound.get_sound_data(1), samples)


@pytest.mark.parametrize('cue', ['ding', 'bsd'])
def test_recorded_pv5_chimes_bound_pcm_with_master_boost_and_unity_cue_gain(cue):
  sound = engine()
  sound.update_sound_profile(ProfileSM())
  sound.current_volume = 2.0
  if cue == 'ding':
    sound.update_alert(CHIME_TYPE, CHIME_TYPE)
  else:
    sound.manual_bsd.gain = 1.0
    sound.update_alert(A.prompt, sound.manual_bsd_type)

  boosted = sound.loaded_sounds[sound.current_alert] * sound.current_volume
  assert np.any(np.abs(boosted) > 1.0)
  np.testing.assert_array_equal(sound.get_sound_data(len(boosted)), np.clip(boosted, -1.0, 1.0))


def test_pv5_chime_clipping_preserves_existing_dm_warning_gains():
  sound = engine()
  sound.update_sound_profile(ProfileSM())
  sound.current_volume = 2.0

  sound.update_alert(A.promptDistracted, 'driverDistracted2/permanent')
  pcm = sound.loaded_sounds[A.promptDistracted]
  np.testing.assert_array_equal(sound.get_sound_data(len(pcm)), pcm * 2.0)

  sound.update_alert(A.warningImmediate, 'driverDistracted3/permanent', critical=True)
  pcm = sound.loaded_sounds[A.warningImmediate]
  critical_gain = sound.critical_gains[A.warningImmediate]
  np.testing.assert_array_equal(sound.get_sound_data(len(pcm)), pcm * critical_gain)


def test_ding_gain_uses_original_level_with_a_stale_native_registry():
  cls = production_class()
  read_gain = cls.update_language.__globals__['read_pv5_chime_gain']

  def get(key, *, return_default):
    raise UnknownKeyName(key)

  assert read_gain(NS(get=get), 'Pv5LaneChangeChimeVolume', fallback=100) == 1.0


@pytest.mark.parametrize('kind', ['missing', 'invalid_header', 'wrong_duration', 'truncated'])
@pytest.mark.parametrize('cue,duration_ms', [(CHIME_TYPE, CHIME_DURATION_MS), (COMPLETE_CUE, COMPLETE_CUE_MS)])
def test_optional_ding_failure_keeps_official_and_legacy_warnings(tmp_path, kind, cue, duration_ms):
  sound = engine()
  legacy_prompt = sound.legacy_sounds[A.prompt]
  official_prompt = sound.pv5_sounds[A.prompt]
  helpers = sound.load_sounds.__globals__
  read_ding = helpers['read_maneuver_ding']
  filename = helpers['sound_list'][cue][0]
  file = tmp_path / filename
  expected_frames = 48 * duration_ms
  if kind == 'invalid_header':
    file.write_bytes(b'invalid WAV')
  elif kind in ('wrong_duration', 'truncated'):
    with wave.open(str(file), 'wb') as wav:
      wav.setnchannels(1)
      wav.setsampwidth(2)
      wav.setframerate(48000)
      wav.writeframes(b'\x01\x00' * (expected_frames if kind == 'truncated' else expected_frames - 1))
    if kind == 'truncated':
      file.write_bytes(file.read_bytes()[:-2])
  with pytest.raises((OSError, EOFError, ValueError, wave.Error)):
    read_ding(str(file), duration_ms)

  helpers['read_maneuver_ding'] = lambda path, duration: read_ding(str(file) if path.endswith(filename) else path, duration)
  sound.load_sounds()
  sound.update_sound_profile(ProfileSM())
  assert sound.pv5_pack_ready and sound.pv5_profile
  assert cue not in sound.legacy_sounds and cue not in sound.pv5_sounds
  np.testing.assert_array_equal(sound.legacy_sounds[A.prompt], legacy_prompt)
  np.testing.assert_array_equal(sound.pv5_sounds[A.prompt], official_prompt)
  sound.update_alert(A.prompt)
  assert np.any(sound.get_sound_data(len(official_prompt)))
