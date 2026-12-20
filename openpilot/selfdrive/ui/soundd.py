import math
import numpy as np
import os
import time
import wave


from openpilot.cereal import car, log, messaging
from openpilot.common.basedir import BASEDIR
from openpilot.common.filter_simple import FirstOrderFilter
from openpilot.common.hud_driving_feedback import (
  STEERING_WARNING_SERVICES, lane_change_completion_active, pv5_steering_warning, wheel_slip_audio_state,
)
from openpilot.common.params import Params, UnknownKeyName
from openpilot.common.pv5_lane_departure_alert import (
  MODEL_LDW_ALERT, OEM_LDW_ALERT, oem_ldw_alert_fresh, OEM_LDW_BSD_CRITICAL_ALERT, oem_ldw_bsd_critical_fresh,
)
from openpilot.common.realtime import Ratekeeper
from openpilot.common.utils import retry
from openpilot.common.swaglog import cloudlog
from openpilot.selfdrive.car.openpilot_toggle import CruiseMainOpenpilotToggle
from openpilot.selfdrive.selfdrived.pv5_lane_change_alert import (
  CHIME_DURATION_MS, CHIME_REST_MS, CHIME_TYPE, CHIME_WINDOW_NS, can_play_lane_change_chime,
  COMPLETE_CUE, COMPLETE_CUE_MS, COMPLETE_EVENT, COMPLETE_HOLD_NS,
)
from openpilot.selfdrive.ui.pv5_manual_bsd import ManualBsd
from openpilot.selfdrive.ui.pv5_sound_assets import load_official_sound_pack

from openpilot.system import micd
from openpilot.system.hardware import HARDWARE

SAMPLE_RATE = 48000
SAMPLE_BUFFER = 4096 # (approx 100ms)
MAX_VOLUME = 1.0
MIN_VOLUME = 0.1
SELFDRIVE_STATE_TIMEOUT = 5 # 5 seconds
FILTER_DT = 1. / (micd.SAMPLE_RATE / micd.FFT_SAMPLES)

AMBIENT_DB = 24 # DB where MIN_VOLUME is applied
DB_SCALE = 30 # AMBIENT_DB + DB_SCALE is where MAX_VOLUME is applied

VOLUME_BASE = 20
if HARDWARE.get_device_type() == "tizi":
  AMBIENT_DB = 30
  VOLUME_BASE = 10

AudibleAlert = car.CarControl.HUDControl.AudibleAlert
ButtonType = car.CarState.ButtonEvent.Type


sound_list: dict[int | str, tuple[str, int | None, float]] = {
  # AudibleAlert, file name, play count (none for infinite)
  AudibleAlert.engage: ("engage.wav", 1, MAX_VOLUME),
  AudibleAlert.disengage: ("disengage.wav", 1, MAX_VOLUME),
  AudibleAlert.refuse: ("refuse.wav", 1, MAX_VOLUME),

  AudibleAlert.prompt: ("prompt.wav", 1, MAX_VOLUME),
  CHIME_TYPE: ("pv5_maneuver_ding.wav", 1, MAX_VOLUME),
  COMPLETE_CUE: ("pv5_lane_change_complete.wav", 1, MAX_VOLUME),
  AudibleAlert.promptRepeat: ("prompt.wav", None, MAX_VOLUME),
  AudibleAlert.promptDistracted: ("prompt_distracted.wav", None, MAX_VOLUME),

  AudibleAlert.warningSoft: ("warning_soft.wav", None, MAX_VOLUME),
  AudibleAlert.warningImmediate: ("warning_immediate.wav", None, MAX_VOLUME),

  AudibleAlert.longEngaged: ("tici_engaged.wav", None, MAX_VOLUME),
  AudibleAlert.longDisengaged: ("tici_disengaged.wav", None, MAX_VOLUME),
  AudibleAlert.trafficSignGreen: ("traffic_sign_green.wav", None, MAX_VOLUME),
  AudibleAlert.trafficSignChanged: ("traffic_sign_changed.wav", None, MAX_VOLUME),
  AudibleAlert.trafficError: ("audio_traffic_error.wav", None, MAX_VOLUME),
  AudibleAlert.bsdWarning: ("audio_car_watchout.wav", None, MAX_VOLUME),
  AudibleAlert.laneChange: ("audio_lane_change.wav", None, MAX_VOLUME),
  AudibleAlert.stopStop: ("audio_stopstop.wav", None, MAX_VOLUME),
  AudibleAlert.stopping: ("audio_stopping.wav", None, MAX_VOLUME),
  AudibleAlert.autoHold: ("audio_auto_hold.wav", None, MAX_VOLUME),
  AudibleAlert.engage2: ("audio_engage.wav", None, MAX_VOLUME),
  AudibleAlert.disengage2:  ("audio_disengage.wav", None, MAX_VOLUME),
  AudibleAlert.speedDown:  ("audio_speed_down.wav", None, MAX_VOLUME),
  AudibleAlert.audioTurn: ("audio_turn.wav", None, MAX_VOLUME),
  AudibleAlert.reverseGear: ("reverse_gear.wav", 1, MAX_VOLUME),
  AudibleAlert.audio1: ("audio_1.wav", None, MAX_VOLUME),
  AudibleAlert.audio2: ("audio_2.wav", None, MAX_VOLUME),
  AudibleAlert.audio3: ("audio_3.wav", None, MAX_VOLUME),
  AudibleAlert.audio4: ("audio_4.wav", None, MAX_VOLUME),
  AudibleAlert.audio5: ("audio_5.wav", None, MAX_VOLUME),
  AudibleAlert.audio6: ("audio_6.wav", None, MAX_VOLUME),
  AudibleAlert.audio7: ("audio_7.wav", None, MAX_VOLUME),
  AudibleAlert.audio8: ("audio_8.wav", None, MAX_VOLUME),
  AudibleAlert.audio9: ("audio_9.wav", None, MAX_VOLUME),
  AudibleAlert.audio10: ("audio_10.wav", None, MAX_VOLUME),
  AudibleAlert.radarCutin: ("prompt.wav", 1, MAX_VOLUME),
  AudibleAlert.systemReady: ("prompt.wav", 1, MAX_VOLUME),
}
if HARDWARE.get_device_type() == "tizi":
  sound_list.update({
    AudibleAlert.engage: ("engage_tizi.wav", 1, MAX_VOLUME),
    AudibleAlert.disengage: ("disengage_tizi.wav", 1, MAX_VOLUME),
  })

def _param_string(value) -> str:
  if isinstance(value, (bytes, bytearray, memoryview)):
    return bytes(value).decode("utf-8", errors="replace")
  return str(value or "")


def read_pv5_chime_gain(params: Params, key: str, fallback: int) -> float:
  try:
    percentage = int(params.get(key, return_default=True))
  except (TypeError, ValueError, OverflowError, UnknownKeyName):
    percentage = fallback
  return max(0, min(200, percentage)) / 100.0

def read_sound_language_setting(params: Params) -> str:
  sound_lang = _param_string(params.get("SoundLanguageSetting", return_default=True)).strip()
  if sound_lang and sound_lang.lower() != "auto":
    return sound_lang
  return _param_string(params.get("LanguageSetting", return_default=True)).strip() or "en"

def sound_asset_dir_for_language(lang: str | bytes | None) -> str:
  if isinstance(lang, (bytes, bytearray, memoryview)):
    raw = bytes(lang).decode("utf-8", errors="replace")
  else:
    raw = str(lang or "")
  normalized = raw.strip().replace("_", "-").lower()
  if normalized.startswith("main-"):
    normalized = normalized[5:]
  if normalized == "ko" or normalized.startswith("ko-"):
    return "sounds"
  if normalized in ("zh-chs", "zh-hans") or normalized.startswith("zh"):
    return "sounds_chs"
  return "sounds_eng"

def resolve_sound_path(sound_dir: str, fallback_dir: str, filename: str) -> str:
  path = os.path.join(sound_dir, filename)
  if os.path.exists(path):
    return path

  fallback_path = os.path.join(fallback_dir, filename)
  if os.path.exists(fallback_path):
    return fallback_path

  prompt_path = os.path.join(fallback_dir, "prompt.wav")
  if os.path.exists(prompt_path):
    cloudlog.error(f"soundd missing asset {filename}, using prompt.wav")
    return prompt_path

  raise FileNotFoundError(f"soundd missing assets: {path}, {fallback_path}, and {prompt_path}")

def read_maneuver_ding(path, duration_ms=CHIME_DURATION_MS):
  frames = SAMPLE_RATE * duration_ms // 1000
  with wave.open(path, 'rb') as wav:
    if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate(), wav.getnframes()) != (1, 2, SAMPLE_RATE, frames):
      raise ValueError('Invalid PV5 maneuver ding format or duration')
    data = wav.readframes(frames)
  if len(data) != 2 * frames:
    raise ValueError('Truncated PV5 maneuver ding')
  return np.frombuffer(data, dtype='<i2').astype(np.float32) / 32768.0


def check_selfdrive_timeout_alert(sm):
  ss_missing = time.monotonic() - sm.recv_time['selfdriveState']

  if ss_missing > SELFDRIVE_STATE_TIMEOUT:
    if sm['selfdriveState'].enabled and (ss_missing - SELFDRIVE_STATE_TIMEOUT) < 10:
      return True

  return False


def dm_warning_volume(alert, alert_type, volume):
  """Protect DM's two audible stages at the final PCM gain, not its shared asset.

  Event stage 1 is visual-only; stage 2 is the first sound and stage 3 is final.
  Other events (including navigation) reuse these sounds without DM's gain rule.
  """
  if alert_type in ('driverDistracted3/permanent', 'driverUnresponsive3/permanent') and alert == AudibleAlert.warningImmediate:
    return MAX_VOLUME
  if alert_type in ('driverDistracted2/permanent', 'driverUnresponsive2/permanent') and alert == AudibleAlert.promptDistracted:
    return max(0.7, volume)
  return volume

def linear_resample(samples, original_rate, new_rate):
    if original_rate == new_rate:
        return samples

    # Calculate the resampling factor and the number of samples in the resampled signal
    resampling_factor = float(new_rate) / original_rate
    num_resampled_samples = int(len(samples) * resampling_factor)

    # Create the resampled signal array
    resampled = np.zeros(num_resampled_samples, dtype=np.float32)

    for i in range(num_resampled_samples):
        # Calculate the original sample index
        orig_index = i / resampling_factor

        # Find the two nearest original samples
        lower_index = int(orig_index)
        upper_index = min(lower_index + 1, len(samples) - 1)

        # Perform linear interpolation
        resampled[i] = (samples[lower_index] * (upper_index - orig_index) +
                        samples[upper_index] * (orig_index - lower_index))

    return resampled


class Soundd:
  _frames_to_next_ding = 0
  _pv5_live_engage_gain = False
  _engage_gain_alerts = frozenset((AudibleAlert.engage, AudibleAlert.disengage, AudibleAlert.reverseGear))
  _maneuver_cues = frozenset((CHIME_TYPE, COMPLETE_CUE))
  lane_change_chime_gain = MAX_VOLUME
  manual_bsd_type = 'pv5ManualBsd'
  wheel_slip_type = 'pv5WheelSlip'
  current_alert_critical = False
  steering_attention = False
  steering_attention_pending = False
  selfdrive_timeout_alert = False

  def __init__(self):
    self.params = Params()
    self.manual_bsd = ManualBsd()
    self._wheel_slip_episode = 0
    self._oem_ldw_episode = 0
    self._oem_ldw_bsd_until = 0
    self._lane_change_chime_start = 0
    self._lane_change_complete_start = time.monotonic_ns()
    self.soundVolumeAdjust = 1.0
    self._startup_engage_gain = self.params.get_int('SoundVolumeAdjustEngage') / 100.0
    self.engage_gain = self._startup_engage_gain
    self.carrot_count_down = 0

    self.lang = read_sound_language_setting(self.params)
    self.next_language_check_time = 0.0
    self.load_sounds()

    self.current_alert = AudibleAlert.none
    self.current_alert_type = ""
    self.current_volume = MIN_VOLUME
    self.current_sound_frame = 0

    self.spl_filter_weighted = FirstOrderFilter(0, 2.5, FILTER_DT, initialized=False)

  def load_sounds(self):
    loaded_sounds: dict[int | str, np.ndarray] = {}
    critical_gains: dict[int | str, float] = {}
    sound_dir = os.path.join(BASEDIR, "openpilot", "selfdrive", "assets", sound_asset_dir_for_language(self.lang))
    fallback_dir = os.path.join(BASEDIR, "openpilot", "selfdrive", "assets", "sounds_eng")

    # Load all sounds
    for sound in sound_list:
      filename, play_count, volume = sound_list[sound]
      if sound in self._maneuver_cues:
        # Optional, language-independent cues have no warning-sound fallback.
        duration = COMPLETE_CUE_MS if sound == COMPLETE_CUE else CHIME_DURATION_MS
        try:
          loaded_sounds[sound] = read_maneuver_ding(os.path.join(fallback_dir, filename), duration)
        except (OSError, EOFError, ValueError, MemoryError, wave.Error):
          cloudlog.exception(f'PV5 maneuver cue unavailable: {filename}')
        continue
      path = resolve_sound_path(sound_dir, fallback_dir, filename)
      wavefile = wave.open(path, 'r')

      #assert wavefile.getnchannels() == 1
      assert wavefile.getsampwidth() == 2
      #assert wavefile.getframerate() == SAMPLE_RATE

      actual_sample_rate = wavefile.getframerate()

      nchannels = wavefile.getnchannels()
      #print("nchannels=", nchannels, ",sound=", sound_list[sound])
      assert nchannels in [1,2]
      #print("loading...")

      length = wavefile.getnframes()
      frames = wavefile.readframes(length)
      samples = np.frombuffer(frames, dtype=np.int16)

      if nchannels == 2:
        samples = samples[0::2] / 2 + samples[1::2] / 2

      resampled_samples = linear_resample(samples, actual_sample_rate, SAMPLE_RATE) * volume

      pcm = resampled_samples.astype(np.float32) / (2**16/2)
      loaded_sounds[sound] = pcm
      peak = float(np.max(np.abs(pcm), initial=0.0))
      critical_gains[sound] = 1.0 / peak if 0.0 < peak < 1.0 else MAX_VOLUME

    self.loaded_sounds = loaded_sounds
    self.critical_gains = critical_gains
    self.legacy_sounds, self.legacy_gains = loaded_sounds, critical_gains
    try:
      self.pv5_sounds, self.pv5_gains = load_official_sound_pack(
        os.path.join(BASEDIR, 'openpilot', 'selfdrive', 'assets', 'sounds_pv5_official'),
        sound_list, AudibleAlert, loaded_sounds, critical_gains)
      self.pv5_pack_ready = True
    except (OSError, EOFError, ValueError, MemoryError, wave.Error):
      # A missing/corrupt new asset must not remove the existing warning pack.
      cloudlog.exception('PV5 official sound pack unavailable; retaining legacy warnings')
      self.pv5_sounds, self.pv5_gains = loaded_sounds, critical_gains
      self.pv5_pack_ready = False
    self.pv5_profile = bool(getattr(self, 'pv5_profile', False) and self.pv5_pack_ready)
    if self.pv5_profile:
      self.loaded_sounds, self.critical_gains = self.pv5_sounds, self.pv5_gains
    self.active_sound_pack = self.loaded_sounds, self.critical_gains

  def update_sound_profile(self, sm) -> None:
    # carParams is already subscribed for steering notices. No file reads or
    # reloading on this path; switch preloaded dictionaries only between sounds.
    cp = sm['carParams']
    self._pv5_live_engage_gain = sm.valid.get('carParams', False) and cp.carFingerprint == 'KIA_PV5' and not cp.notCar
    if self.current_alert != AudibleAlert.none:
      return
    wanted = self._pv5_live_engage_gain and self.pv5_pack_ready
    if wanted != self.pv5_profile:
      self.pv5_profile = wanted
      self.loaded_sounds, self.critical_gains = ((self.pv5_sounds, self.pv5_gains) if wanted
                                               else (self.legacy_sounds, self.legacy_gains))
      self.active_sound_pack = self.loaded_sounds, self.critical_gains

  def update_language(self) -> None:
    now = time.monotonic()
    if now < self.next_language_check_time:
      return
    self.next_language_check_time = now + 1.0

    self.manual_bsd.enabled = bool(self.params.get('Pv5ManualBsdSound', return_default=True))
    if self.manual_bsd.enabled:
      self.manual_bsd.gain = read_pv5_chime_gain(self.params, 'Pv5ManualBsdVolume', fallback=0)
    if self._pv5_live_engage_gain:
      self.engage_gain = read_pv5_chime_gain(self.params, 'SoundVolumeAdjustEngage', fallback=10)
    self.lane_change_chime_gain = read_pv5_chime_gain(self.params, 'Pv5LaneChangeChimeVolume', fallback=100)
    lang = read_sound_language_setting(self.params)
    if lang == self.lang or self.current_alert in self._maneuver_cues:
      return
    self.lang = lang
    self.load_sounds()
    self.current_sound_frame = 0
    cloudlog.info(f"soundd language changed: {self.lang} ({sound_asset_dir_for_language(self.lang)})")

  def get_sound_data(self, frames): # get "frames" worth of data from the current alert sound, looping when required

    ret = np.zeros(frames, dtype=np.float32)
    # Count on the output sample clock: an early event or callback boundary
    # must not shorten the quiet time between two audible strikes.
    prior_interval = self._frames_to_next_ding
    if prior_interval:
      self._frames_to_next_ding = max(0, prior_interval - frames)
    alert, alert_type, volume = self.current_alert, self.current_alert_type, self.current_volume
    critical = self.current_alert_critical
    engage_cue = alert in self._engage_gain_alerts
    engage_gain = self._current_engage_gain if engage_cue else None
    # Snapshot samples and gains together so a completed tone's callback tail
    # cannot observe the next profile's gain during a main-thread switch.
    pack = getattr(self, 'active_sound_pack', None)
    loaded_sounds, critical_gains = pack if pack is not None else (self.loaded_sounds, getattr(self, 'critical_gains', {}))

    if alert != AudibleAlert.none:
      num_loops = 1 if alert_type == self.manual_bsd_type else sound_list[alert][1]
      sound_data = loaded_sounds.get(alert)
      if sound_data is None:  # A profile reload can retire an optional clip between snapshots.
        return ret
      written_frames = 0
      if alert == CHIME_TYPE and self.current_sound_frame == 0:
        written_frames = min(frames, prior_interval)
        if written_frames < frames:
          self._frames_to_next_ding = max(0, len(sound_data) + SAMPLE_RATE * CHIME_REST_MS // 1000 - (frames - written_frames))
      playable_frames = frames
      if alert_type == OEM_LDW_BSD_CRITICAL_ALERT:
        remaining_ns = self._oem_ldw_bsd_until - time.monotonic_ns()
        playable_frames = min(frames, max(0, remaining_ns * SAMPLE_RATE // 1_000_000_000))

      current_sound_frame = self.current_sound_frame % len(sound_data)
      loops = self.current_sound_frame // len(sound_data)

      while written_frames < playable_frames and (num_loops is None or loops < num_loops):
        available_frames = sound_data.shape[0] - current_sound_frame
        frames_to_write = min(available_frames, playable_frames - written_frames)
        ret[written_frames:written_frames+frames_to_write] = sound_data[current_sound_frame:current_sound_frame+frames_to_write]
        written_frames += frames_to_write
        self.current_sound_frame += frames_to_write
        current_sound_frame += frames_to_write
        if current_sound_frame == len(sound_data):
          current_sound_frame = 0
          loops += 1

    if critical:
      gain = critical_gains.get(alert, MAX_VOLUME)
      if engage_cue:
        # Preserve normalization after the startup scale, including muted PCM.
        ret *= self._startup_engage_gain
        scale = abs(self._startup_engage_gain)
        gain = gain / scale if 0.0 < scale < gain else MAX_VOLUME
      return ret * gain
    if alert_type == self.manual_bsd_type:
      gain = self.manual_bsd.gain
    elif alert in self._maneuver_cues:
      gain = self.lane_change_chime_gain
    else:
      if engage_gain is not None:
        ret *= engage_gain
      return ret * dm_warning_volume(alert, alert_type, volume)
    ret *= volume
    ret *= gain
    # The two float32 multiplications can overshoot full scale at unity gain.
    if abs(volume) > MAX_VOLUME or gain > MAX_VOLUME:
      np.clip(ret, -1.0, 1.0, out=ret)
    return ret

  def callback(self, data_out: np.ndarray, frames: int, time, status) -> None:
    if status:
      cloudlog.warning(f"soundd stream over/underflow: {status}")

    data_out[:frames, 0] = self.get_sound_data(frames)

  def update_alert(self, new_alert, alert_type="", *, critical=False, restart=False):
    if new_alert != AudibleAlert.none and new_alert not in self.loaded_sounds:
      cloudlog.error(f"soundd received unsupported alert {new_alert}")
      new_alert = AudibleAlert.none

    current_alert_played_once = (
      self.current_alert == AudibleAlert.none or
      self.current_alert not in self.loaded_sounds or
      self.current_sound_frame >= len(self.loaded_sounds[self.current_alert])
    )
    current_type = getattr(self, 'current_alert_type', '')
    if (current_type in (self.manual_bsd_type, self.wheel_slip_type, OEM_LDW_ALERT, CHIME_TYPE)
        and new_alert == self.current_alert and alert_type != current_type):
      restart = True

    if ((self.current_alert != new_alert and (new_alert != AudibleAlert.none or current_alert_played_once))
        or (new_alert != AudibleAlert.none and (restart or critical and not self.current_alert_critical))):
      if new_alert in self._engage_gain_alerts:
        # Settings edits apply to the next play, including when this one is muted.
        self._current_engage_gain = self.engage_gain if self._pv5_live_engage_gain else self._startup_engage_gain
      self.current_alert = new_alert
      self.current_sound_frame = 0
      self.current_alert_type = alert_type
      self.current_alert_critical = critical
    elif self.current_alert == new_alert:
      # The same WAV may now belong to a different event; do not retain DM gain.
      self.current_alert_type = alert_type
      self.current_alert_critical = critical

  def update_carrot_alert(self, sm, new_alert):
    if new_alert == AudibleAlert.none:
      # The event lasts 0.2s, but the spoken lane announcement is longer.
      # Let it finish once before navigation countdown replaces it. Real
      # selfdrive alerts still interrupt immediately through the normal path.
      if (self.current_alert == AudibleAlert.laneChange and self.current_alert in self.loaded_sounds and
          self.current_sound_frame < len(self.loaded_sounds[self.current_alert])):
        return new_alert
      count_down = sm['carrotMan'].leftSec
      if self.carrot_count_down != count_down:
        self.carrot_count_down = count_down
        if count_down == 0:
          new_alert = AudibleAlert.longDisengaged
        elif 0 < count_down <= 10:
          new_alert = getattr(AudibleAlert, f'audio{count_down}')
        elif count_down == 11:
          new_alert = AudibleAlert.promptDistracted

    return new_alert

  def get_audible_alert(self, sm, steering_attention=False, *, steering_limit=False):
    # Distinguish a new angle-limit escalation from an ongoing DM advisory.
    # Emit one prompt per episode; vehicle/timeout sounds always take priority.
    steering_level = 3 if steering_limit else 2 if steering_attention else 0
    self.steering_attention_pending = bool(steering_level and (
      self.steering_attention_pending or steering_level > self.steering_attention))
    self.steering_attention = steering_level
    state_updated = sm.updated['selfdriveState']
    if not state_updated and check_selfdrive_timeout_alert(sm):
      self.update_alert(AudibleAlert.warningImmediate, critical=True)
      self.selfdrive_timeout_alert = True
      return
    if self.selfdrive_timeout_alert:
      self.selfdrive_timeout_alert = False
      if not state_updated:
        self.update_alert(AudibleAlert.none)
        return

    current_type = getattr(self, 'current_alert_type', '')
    if state_updated or sm.updated['carrotMan'] or self.steering_attention_pending or current_type == OEM_LDW_BSD_CRITICAL_ALERT:
      state = sm['selfdriveState']
      state_fresh = state_updated or time.monotonic() - sm.recv_time['selfdriveState'] <= SELFDRIVE_STATE_TIMEOUT
      if state.alertType == OEM_LDW_BSD_CRITICAL_ALERT:
        state_fresh = oem_ldw_bsd_critical_fresh(sm, time.monotonic_ns())
        self._oem_ldw_bsd_until = state.pv5OemLdwBsdUntil if state_fresh else 0
      new_alert = state.alertSound.raw if state_fresh else AudibleAlert.none
      critical = state_fresh and state.alertStatus == log.SelfdriveState.AlertStatus.critical
      scc_silent = state.alertType == 'pv5SccDecelSilent/warning'
      collision_silent = state.alertType == 'pv5CollisionRiskSilent/permanent'
      silent_risk = scc_silent or collision_silent
      if critical and new_alert == AudibleAlert.none and not silent_risk:
        new_alert = AudibleAlert.warningImmediate
      alert_type = state.alertType if new_alert != AudibleAlert.none else ""
      scc_pulse = critical and state.alertType == 'pv5SccDecel/warning' and new_alert == AudibleAlert.prompt
      collision_pulse = critical and state.alertType == 'pv5CollisionRisk/permanent' and new_alert == AudibleAlert.prompt
      restart = (scc_pulse and not getattr(self, '_scc_pulse_active', False) or
                 collision_pulse and not getattr(self, '_collision_pulse_active', False))
      self._scc_pulse_active = scc_pulse
      self._collision_pulse_active = collision_pulse
      oem_ldw_bsd_cleared = current_type == OEM_LDW_BSD_CRITICAL_ALERT and (
        not critical or state.alertType != OEM_LDW_BSD_CRITICAL_ALERT)
      if oem_ldw_bsd_cleared:
        # A continuous critical tone has no finishing tail when its source expires or preempts.
        self.current_alert = AudibleAlert.none
        self.current_alert_type = ""
        self.current_alert_critical = False
        self._oem_ldw_bsd_until = 0
      wheel_slip_preempted = current_type == self.wheel_slip_type and state.alertStatus != log.SelfdriveState.AlertStatus.normal
      oem_ldw_preempted = current_type == OEM_LDW_ALERT and state.alertType not in ("", OEM_LDW_ALERT, MODEL_LDW_ALERT)
      if state_fresh and new_alert == AudibleAlert.none and (wheel_slip_preempted or oem_ldw_preempted):
        self.current_alert = AudibleAlert.none
        self.current_alert_type = ""
      if current_type == CHIME_TYPE and (not state_fresh or not sm.valid['selfdriveState']
          or not state.pv5LaneChangeChimeMonoTime or not can_play_lane_change_chime(state, allow_wait=True)):
        self.current_alert = AudibleAlert.none
        self.current_alert_type = ""
      if new_alert == AudibleAlert.none and self.steering_attention_pending:
        self.steering_attention_pending = False
        alert_type = 'pv5SteeringAngleLimit' if steering_limit else 'pv5SteeringAttention'
        new_alert, critical = AudibleAlert.prompt, True
        restart = True
      elif not (critical and silent_risk):
        new_alert = self.update_carrot_alert(sm, new_alert)
      self.update_alert(new_alert, alert_type, critical=critical, restart=restart)

  def update_manual_bsd_audio(self, state, edge):
    quiet = state.alertSound.raw == AudibleAlert.none and state.alertStatus != log.SelfdriveState.AlertStatus.critical
    if edge and quiet and (self.current_alert == AudibleAlert.none or
                           self.current_alert_type in (self.wheel_slip_type, OEM_LDW_ALERT, *self._maneuver_cues)):
      self.update_alert(AudibleAlert.prompt, self.manual_bsd_type)
    elif self.current_alert_type == self.manual_bsd_type and (not quiet or not self.manual_bsd.eligible):
      self.current_alert = AudibleAlert.none
      self.current_alert_type = ""

  def update_wheel_slip_audio(self, sm, now):
    active, episode, state = wheel_slip_audio_state(sm, now)
    if episode == 0:
      self._wheel_slip_episode = 0
    if not active or not episode or episode == self._wheel_slip_episode:
      return
    # Drop a preempted cue instead of playing it later in the same episode.
    self._wheel_slip_episode = episode
    if (state is not None and state.alertStatus == log.SelfdriveState.AlertStatus.normal
        and state.alertSound.raw == AudibleAlert.none
        and (self.current_alert == AudibleAlert.none or self.current_alert_type in self._maneuver_cues)):
      self.update_alert(AudibleAlert.prompt, self.wheel_slip_type)

  def update_oem_ldw_audio(self, sm, now):
    if not sm.updated['selfdriveState'] or not oem_ldw_alert_fresh(sm, int(now * 1e9)):
      return
    state = sm['selfdriveState']
    episode = state.pv5OemLaneDepartureEpisode
    if not episode or episode == self._oem_ldw_episode:
      return

    # Consume the start even if a higher-priority cue won. Do not queue a late beep.
    self._oem_ldw_episode = episode
    if (state.alertType in (OEM_LDW_ALERT, MODEL_LDW_ALERT) and state.alertStatus == log.SelfdriveState.AlertStatus.userPrompt
        and state.alertSound.raw == AudibleAlert.none
        and (self.current_alert == AudibleAlert.none or self.current_alert_type in self._maneuver_cues)):
      self.update_alert(AudibleAlert.prompt, OEM_LDW_ALERT)

  def update_lane_change_audio(self, sm, now_ns):
    if not sm.updated['selfdriveState'] or not sm.valid['selfdriveState']:
      return
    state = sm['selfdriveState']
    start = state.pv5LaneChangeChimeMonoTime
    if not (start > 0 and 0 <= now_ns - start <= CHIME_WINDOW_NS and start > self._lane_change_chime_start):
      return
    # Consume edges masked by an existing warning instead of replaying them later.
    self._lane_change_chime_start = start
    if self._frames_to_next_ding > SAMPLE_RATE * CHIME_WINDOW_NS // 1_000_000_000:
      return  # Drop an overlapping request instead of queuing a late cue.
    if (self.lane_change_chime_gain > 0 and CHIME_TYPE in self.loaded_sounds
        and can_play_lane_change_chime(state, allow_wait=True) and state.alertSound.raw == AudibleAlert.none
        and (self.current_alert == AudibleAlert.none or self.current_alert_type == CHIME_TYPE) and not self.manual_bsd.eligible):
      # A late audio callback may still own the previous pulse when the next one is due.
      self.update_alert(CHIME_TYPE, CHIME_TYPE, restart=True)

  def update_lane_change_complete_audio(self, sm, now_ns, *, steering_warning=0):
    state, cp = sm['selfdriveState'], sm['carParams']
    event, stamp = state.pv5LaneChangeCompleteMonoTime, sm.logMonoTime['selfdriveState']
    fresh = sm.valid['selfdriveState'] and 0 < event <= stamp <= now_ns and now_ns - stamp <= CHIME_WINDOW_NS
    allowed = (fresh and not steering_warning and sm.valid['carParams'] and cp.brand == 'hyundai' and cp.carFingerprint == 'KIA_PV5'
               and not (cp.notCar or cp.passive or state.parkedDashcamBlocking)
               and state.alertType == COMPLETE_EVENT and state.alertStatus == 'normal' and state.alertSound.raw == AudibleAlert.none
               and now_ns - event < COMPLETE_HOLD_NS and lane_change_completion_active(state, sm, now_ns))
    if self.current_alert == COMPLETE_CUE and (not allowed or self.manual_bsd.eligible):
      self.current_alert = AudibleAlert.none
      self.current_alert_type = ""
    if not (sm.updated['selfdriveState'] and fresh and event > self._lane_change_complete_start):
      return
    # A masked cue is consumed and cannot play later when the warning clears.
    self._lane_change_complete_start = event
    if (allowed and now_ns - event <= CHIME_WINDOW_NS
        and self.lane_change_chime_gain > 0 and COMPLETE_CUE in self.loaded_sounds
        and self.current_alert == AudibleAlert.none and not self.manual_bsd.eligible):
      self.update_alert(COMPLETE_CUE, COMPLETE_CUE)

  def calculate_volume(self, weighted_db):
    volume = ((weighted_db - AMBIENT_DB) / DB_SCALE) * (MAX_VOLUME - MIN_VOLUME) + MIN_VOLUME
    return math.pow(VOLUME_BASE, (np.clip(volume, MIN_VOLUME, MAX_VOLUME) - 1))

  @retry(attempts=10, delay=3)
  def get_stream(self, sd):
    # reload sounddevice to reinitialize portaudio
    sd._terminate()
    sd._initialize()
    return sd.OutputStream(channels=1, samplerate=SAMPLE_RATE, callback=self.callback, blocksize=SAMPLE_BUFFER)

  def soundd_thread(self):
    # sounddevice must be imported after forking processes
    import sounddevice as sd

    sm = messaging.SubMaster(['selfdriveState', 'soundPressure', 'carrotMan', *STEERING_WARNING_SERVICES])
    cruise_main_toggle = CruiseMainOpenpilotToggle(ButtonType.mainCruise)

    with self.get_stream(sd) as stream:
      rk = Ratekeeper(20)

      cloudlog.info(f"soundd stream started: {stream.samplerate=} {stream.channels=} {stream.dtype=} {stream.device=}, {stream.blocksize=}")
      print(f"soundd stream started: {stream.samplerate=} {stream.channels=} {stream.dtype=} {stream.device=}, {stream.blocksize=}")
      while True:
        sm.update(0)
        self.update_sound_profile(sm)
        self.update_language()

        if sm.updated['soundPressure'] and self.current_alert == AudibleAlert.none: # only update volume filter when not playing alert
          self.spl_filter_weighted.update(sm["soundPressure"].soundPressureWeightedDb)
          self.current_volume = self.calculate_volume(float(self.spl_filter_weighted.x)) * self.soundVolumeAdjust

        now = time.monotonic()
        manual_bsd_edge = self.manual_bsd.update(sm, now)
        cruise_toggled = cruise_main_toggle.update(sm['carState'].buttonEvents, sm['selfdriveState'].enabled)
        steering_warning = pv5_steering_warning(sm, now)
        if (cruise_toggled and steering_warning < 2 and sm['selfdriveState'].alertStatus != log.SelfdriveState.AlertStatus.critical
            and not check_selfdrive_timeout_alert(sm)):
          self.update_alert(AudibleAlert.prompt)
        else:
          self.get_audible_alert(sm, steering_warning == 2, steering_limit=steering_warning == 3)

        self.update_manual_bsd_audio(sm['selfdriveState'], manual_bsd_edge)
        self.update_wheel_slip_audio(sm, now)
        self.update_oem_ldw_audio(sm, now)
        self.update_lane_change_audio(sm, int(now * 1e9))
        self.update_lane_change_complete_audio(sm, int(now * 1e9), steering_warning=steering_warning)
        rk.keep_time()

        assert stream.active

        self.soundVolumeAdjust = float(self.params.get_int("SoundVolumeAdjust"))/100.


def main():
  s = Soundd()
  s.soundd_thread()


if __name__ == "__main__":
  main()
