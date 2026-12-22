import pyray as rl
import numpy as np
import time
import threading
from collections.abc import Callable
from enum import Enum
from openpilot.cereal import messaging, car, log
from openpilot.common.filter_simple import FirstOrderFilter
from openpilot.common import pv5_parked_dashcam
from openpilot.common.params import Params
from openpilot.common.pv5_charge_display import can_charge_active, charge_display_parked, charge_source_now_ns, stationary_park
from openpilot.common.pv5_lane_departure_alert import OEM_LDW_BSD_CRITICAL_ALERT, oem_ldw_bsd_critical_fresh
from openpilot.common.swaglog import cloudlog
from openpilot.common.egpu_recovery_status import read_status as read_egpu_recovery, recovery_badge
from openpilot.common.jetlink_status import read_status as read_jetlink_status
from openpilot.selfdrive.modeld.helpers import active_usbgpu_compiled_path, usbgpu_compile_pending
from openpilot.selfdrive.modeld.big_model import model_cache_dir
from openpilot.selfdrive.modeld.big_model_status import delivery_badge, read_big_model_status
from openpilot.selfdrive.ui.carrot_param_cache import RealtimeUiParamSnapshot, TimedSnapshotCache, read_realtime_ui_params
from openpilot.selfdrive.ui.lib.prime_state import PrimeState
from openpilot.system.ui.lib.application import gui_app
from openpilot.system.hardware import HARDWARE, PC, TICI

BACKLIGHT_OFFROAD = 65 if HARDWARE.get_device_type() == "mici" else 50
C3_FAMILY = TICI and HARDWARE.get_device_type() in ('tici', 'tizi')


class UIStatus(Enum):
  DISENGAGED = "disengaged"
  ENGAGED = "engaged"
  OVERRIDE = "override"


class UIState:
  _instance: 'UIState | None' = None

  def __new__(cls):
    if cls._instance is None:
      cls._instance = super().__new__(cls)
      cls._instance._initialize()
    return cls._instance

  def _initialize(self):
    self.params = Params()
    self.params_memory = Params("/dev/shm/params")
    self.sm = messaging.SubMaster(
      [
        "modelV2",
        "controlsState",
        "onroadEvents",
        "liveCalibration",
        "radarState",
        "liveTracks",
        "deviceState",
        "pandaStates",
        "carParams",
        "driverMonitoringState",
        "carState",
        "driverStateV2",
        "roadCameraState",
        "wideRoadCameraState",
        "managerState",
        "selfdriveState",
        "parkedDashcamState",
        "longitudinalPlan",
        "gpsLocationExternal",
        "carOutput",
        "carControl",
        "liveParameters",
        "rawAudioData",
        "carrotMan",
        "carrotNavi",
        "peripheralState",
        "liveDelay",
        "liveTorqueParameters",
        "lateralPlan",
        "customReservedRawData0",
        "customReservedRawData1",
        "obdData",
      ]
    )

    self.prime_state = PrimeState()

    # UI Status tracking
    self.status: UIStatus = UIStatus.DISENGAGED
    self.lat_active: bool = False
    self.started_frame: int = 0
    self.started_time: float = 0.0
    self.critical_alert_rendered_frame: int = -1
    self._engaged_prev: bool = False
    self._started_prev: bool = False

    # Core state variables
    self._realtime_params = TimedSnapshotCache(
      RealtimeUiParamSnapshot(),
      lambda: read_realtime_ui_params(self.params),
    )
    realtime_params = self._realtime_params.refresh(time.monotonic())
    self.is_metric: bool = realtime_params.is_metric
    self.is_release = self.params.get_bool("IsReleaseBranch")
    self.always_on_dm: bool = realtime_params.always_on_dm
    self._record_audio_param: bool = realtime_params.record_audio
    self.started: bool = False
    self.ignition: bool = False
    self.recording_audio: bool = False
    self.parked_dashcam_active: bool = False
    self.park_telemetry_only = False
    self.park_offroad = False
    self.parked_dashcam_screen_off_enabled = realtime_params.pv5_dashcam_screen_off
    self.charge_dashcam_active: bool = False
    self.panda_type: log.PandaState.PandaType = log.PandaState.PandaType.unknown
    self.personality: log.LongitudinalPersonality = log.LongitudinalPersonality.standard
    self.has_longitudinal_control: bool = False
    self.CP: car.CarParams | None = None
    self.light_sensor: float = -1.0
    self._param_update_time: float = 0.0

    # Callbacks
    self._offroad_transition_callbacks: list[Callable[[], None]] = []
    self._engaged_transition_callbacks: list[Callable[[], None]] = []

    # Brightness and UI options
    self.show_brightness_ratio: float = 1.0
    self.show_model_view: int = 0
    self.share_data: bool = False
    self.show_camera_with_cluster: bool = False
    self.usbgpu_present: bool = False
    self.usbgpu_compiled: bool = False
    self.usbgpu_compile_pending: bool = False
    self.usbgpu_delivery_badge = None
    self.usbgpu_recovery_badge = None
    self.usbgpu_loading: bool = False
    self.usbgpu_active: bool = False
    self.usbgpu_startup_failed: bool = False
    self.jetlink_badge = None
    self.obd_ble_dongle: bool = False  # a BLE OBD dongle is picked (ObdBleAddress): mici side column (obdData)
    self.jetlink_status_snapshot = None
    self._jetlink_status_cache = TimedSnapshotCache(None, read_jetlink_status, interval=1.0)

    self.update_params()

  def add_offroad_transition_callback(self, callback: Callable[[], None]):
    self._offroad_transition_callbacks.append(callback)

  def add_engaged_transition_callback(self, callback: Callable[[], None]):
    self._engaged_transition_callbacks.append(callback)

  @property
  def engaged(self) -> bool:
    return self.started and self.sm["selfdriveState"].enabled

  def is_onroad(self) -> bool:
    return self.started

  def is_offroad(self) -> bool:
    return not self.started

  def update(self, *, update_device: bool = True) -> None:
    self.prime_state.start()  # start thread after manager forks ui
    self.sm.update(0)
    self._update_state()
    self._update_status()
    cp = self.CP
    self.park_telemetry_only = (
      self.started and cp is not None and cp.brand == 'hyundai' and cp.carFingerprint == 'KIA_PV5'
      and not cp.notCar and not cp.passive and pv5_parked_dashcam.telemetry_only_requested(self.sm, time.monotonic_ns())
    )
    self.park_offroad = pv5_parked_dashcam.offroad_park_requested(self.sm, time.monotonic_ns(), include_wake=True)
    gui_app.set_recording_inhibited(self.park_telemetry_only or self.park_offroad)
    if self.park_telemetry_only:
      self.recording_audio = False
    self.parked_dashcam_active = (
      self.started and self.CP is not None and self.CP.carFingerprint == 'KIA_PV5' and not self.CP.notCar
      and pv5_parked_dashcam.monitoring_pause_allowed(self.sm, time.monotonic_ns())
    )
    now = time.monotonic()
    source_now = charge_source_now_ns() if self.started else 0
    self.charge_dashcam_active = (
      self.started and charge_display_parked(self.sm, source_now, self.CP)
      and can_charge_active(self.sm['carState'], source_now)
    )
    if now - self._param_update_time > 5.0:
      self.update_params()
    elif self.started and self.pv5_comma_brightness:
      self._update_pv5_jetlink_status(now)
    if update_device:
      device.update()

  def _update_state(self) -> None:
    # Handle panda states updates
    if self.sm.updated["pandaStates"]:
      panda_states = self.sm["pandaStates"]

      if len(panda_states) > 0:
        # Get panda type from first panda
        self.panda_type = panda_states[0].pandaType
        # Check ignition status across all pandas
        if self.panda_type != log.PandaState.PandaType.unknown:
          self.ignition = any(state.ignitionLine or state.ignitionCan for state in panda_states)
    elif self.sm.frame - self.sm.recv_frame["pandaStates"] > 5 * rl.get_fps():
      self.panda_type = log.PandaState.PandaType.unknown

    # Handle wide road camera state updates
    if self.sm.updated["wideRoadCameraState"]:
      cam_state = self.sm["wideRoadCameraState"]
      self.light_sensor = max(100.0 - cam_state.exposureValPercent, 0.0)
    elif not self.sm.alive["wideRoadCameraState"] or not self.sm.valid["wideRoadCameraState"]:
      self.light_sensor = -1

    # Update started state
    self.started = self.sm["deviceState"].started and self.ignition

    # Update recording audio state
    realtime_params = self._realtime_params.refresh(time.monotonic())
    self._record_audio_param = realtime_params.record_audio
    self.recording_audio = self._record_audio_param and self.started
    self.is_metric = realtime_params.is_metric
    self.always_on_dm = realtime_params.always_on_dm
    self.parked_dashcam_screen_off_enabled = realtime_params.pv5_dashcam_screen_off

  def _update_status(self) -> None:
    if self.started and self.sm.updated["selfdriveState"]:
      ss = self.sm["selfdriveState"]
      state = ss.state

      if state in (log.SelfdriveState.OpenpilotState.preEnabled, log.SelfdriveState.OpenpilotState.overriding):
        self.status = UIStatus.OVERRIDE
      else:
        self.status = UIStatus.ENGAGED if ss.enabled else UIStatus.DISENGAGED

      self.lat_active = self.sm["carControl"].latActive

    # Check for engagement state changes
    if self.engaged != self._engaged_prev:
      for callback in self._engaged_transition_callbacks:
        callback()
      self._engaged_prev = self.engaged

    # Handle onroad/offroad transition
    if self.started != self._started_prev or self.sm.frame == 1:
      if self.started:
        self.status = UIStatus.DISENGAGED
        self.started_frame = self.sm.frame
        self.started_time = time.monotonic()

      for callback in self._offroad_transition_callbacks:
        callback()

      self._started_prev = self.started

  def update_params(self) -> None:
    # For slower operations
    self.dashcam_mode = self.params.get("OpenpilotEnabledToggle") in ("0", b"0")
    # Update longitudinal control state
    CP_bytes = self.params.get("CarParamsPersistent")
    if CP_bytes is not None:
      self.CP = messaging.log_from_bytes(CP_bytes, car.CarParams)
      if self.CP.alphaLongitudinalAvailable:
        self.has_longitudinal_control = self.params.get_bool("AlphaLongitudinalEnabled")
      else:
        self.has_longitudinal_control = self.CP.openpilotLongitudinalControl

    self.show_debug_ui = self.params.get_int("ShowDebugUI")
    self.show_date_time = self.params.get_int("ShowDateTime")
    self.show_radar_info = self.params.get_int("ShowRadarInfo")
    self.pv5_comma_brightness = C3_FAMILY and self.CP is not None and not self.CP.notCar and self.CP.carFingerprint == 'KIA_PV5'
    if self.pv5_comma_brightness:
      brightness = self.params.get("ShowCustomBrightness")
      self.show_brightness_ratio = brightness / 100.0 if type(brightness) is int and 0 <= brightness <= 100 else 0.0
    else:
      self.show_brightness_ratio = self.params.get_int("ShowCustomBrightness") / 100.0
    parked_brightness = self.params.get("Pv5ParkedCommaBrightness")
    self.parked_dashcam_brightness = parked_brightness if type(parked_brightness) is int and 1 <= parked_brightness <= 100 else 0
    self.show_model_view = self.params.get_int("ShowModelView")
    self.show_model_daylight75 = self.params.get_bool("ShowModelDaylight75")
    self.share_data = self.params.get_bool("ShareData")
    self.show_camera_with_cluster = self.params.get_int("ShowCameraWithCluster") == 1
    self.usbgpu_present = self.params.get_bool("UsbGpuPresent")
    # Runtime may temporarily fall back to the previous model's PKL. Keep the
    # UI completion state tied to the active model so that fallback use does
    # not look like the newly downloaded model was already compiled.
    self.usbgpu_compiled = active_usbgpu_compiled_path() is not None
    self.usbgpu_compile_pending = usbgpu_compile_pending()
    self.usbgpu_delivery_badge = delivery_badge(read_big_model_status(model_cache_dir()))
    self.usbgpu_loading = self.params.get_bool("UsbGpuLoading")
    self.usbgpu_active = self.params.get_bool("UsbGpuActive")
    self.usbgpu_startup_failed = self.params.get_bool("UsbGpuStartupFailed")
    self.usbgpu_recovery_badge = recovery_badge(read_egpu_recovery())
    if self.pv5_comma_brightness:
      self._update_pv5_jetlink_status(time.monotonic())
    else:
      from openpilot.common.jetlink_status import badge
      self.jetlink_badge = badge()
      self.jetlink_status_snapshot = None
    self.obd_ble_dongle = bool(self.params.get("ObdBleAddress"))

    self._param_update_time = time.monotonic()

  def _update_pv5_jetlink_status(self, now: float) -> None:
    snapshot = self._jetlink_status_cache.refresh(now)
    if snapshot is not None and snapshot is not self.jetlink_status_snapshot:
      from openpilot.common.jetlink_status import badge
      self.jetlink_status_snapshot = snapshot
      self.jetlink_badge = badge(snapshot)


class Device:
  def __init__(self):
    self._ignition = False
    self._interaction_time: float = -1
    self._override_interactive_timeout: int | None = None
    self._interactive_timeout_callbacks: list[Callable] = []
    self._prev_timed_out = False
    self._awake: bool = True
    self._rendering: bool = True
    self._parked_screen_timeout = pv5_parked_dashcam.ParkedScreenTimeout()

    self._offroad_brightness: int = BACKLIGHT_OFFROAD
    self._last_brightness: int = 0
    self._brightness_filter = FirstOrderFilter(BACKLIGHT_OFFROAD, 2.00, 1 / gui_app.target_fps)
    self._parked_brightness_active = False
    self._brightness_thread: threading.Thread | None = None
    self._brightness_timer: int = 20

  @property
  def awake(self) -> bool:
    return self._awake

  def set_override_interactive_timeout(self, timeout: int | None) -> None:
    # Override the interactive timeout duration temporarily
    self._override_interactive_timeout = timeout
    self._reset_interactive_timeout()

  @property
  def interactive_timeout(self) -> int:
    if self._override_interactive_timeout is not None:
      return self._override_interactive_timeout

    ignition_timeout = 10 if gui_app.big_ui() else 5
    return ignition_timeout if ui_state.ignition else 30

  def _reset_interactive_timeout(self) -> None:
    self._interaction_time = time.monotonic() + self.interactive_timeout

  def add_interactive_timeout_callback(self, callback: Callable):
    self._interactive_timeout_callbacks.append(callback)

  def update(self, *, pv5_critical_alert_visible: bool | None = None,
             pv5_park_drive_preparing: bool = False):
    # do initial reset
    if self._interaction_time <= 0:
      self._reset_interactive_timeout()

    self._update_wakefulness(pv5_critical_alert_visible, pv5_park_drive_preparing=pv5_park_drive_preparing)
    self._update_brightness(pv5_critical_alert_visible=pv5_critical_alert_visible,
                            pv5_park_drive_preparing=pv5_park_drive_preparing)

  def set_offroad_brightness(self, brightness: int | None):
    if brightness is None:
      brightness = BACKLIGHT_OFFROAD
    self._offroad_brightness = min(max(brightness, 0), 100)

  def _update_brightness(self, *, pv5_critical_alert_visible: bool | None = None,
                         pv5_park_drive_preparing: bool = False):
    clipped_brightness = self._offroad_brightness

    pv5_brightness = ui_state.pv5_comma_brightness
    if ui_state.started and pv5_brightness and 0.0 < ui_state.show_brightness_ratio <= 1.0:
      clipped_brightness = 100.0 * ui_state.show_brightness_ratio
    elif ui_state.started and ui_state.light_sensor >= 0 and (not pv5_brightness or (
      ui_state.light_sensor <= 100.0 and ui_state.sm.alive["wideRoadCameraState"] and ui_state.sm.valid["wideRoadCameraState"]
    )):
      clipped_brightness = ui_state.light_sensor

      # CIE 1931 - https://www.photonstophotos.net/GeneralTopics/Exposure/Psychometric_Lightness_and_Gamma.htm
      if clipped_brightness <= 8:
        clipped_brightness = clipped_brightness / 903.3
      else:
        clipped_brightness = ((clipped_brightness + 16.0) / 116.0) ** 3.0

      clipped_brightness = float(np.clip(100.0 * clipped_brightness, 10.0, 100.0))
      if not pv5_brightness:
        ratio = ui_state.show_brightness_ratio
        if ratio <= 0.0:
          try:
            exp_val = ui_state.sm['wideRoadCameraState'].exposureValPercent
            auto_ratio = float(np.interp(exp_val, [0.0, 15.0], [0.8, 0.3]))
            clipped_brightness *= auto_ratio
          except Exception:
            pass
        elif self._brightness_timer <= 0:
          clipped_brightness *= ratio
        else:
          self._brightness_timer -= 1

    else:
      self._brightness_timer = 20

    parked_brightness = ui_state.parked_dashcam_brightness
    parked_active = parked_brightness > 0 and (ui_state.parked_dashcam_active or getattr(ui_state, 'charge_dashcam_active', False))
    parked_active = parked_active and not pv5_park_drive_preparing
    if parked_active:
      if pv5_critical_alert_visible is None:
        state = ui_state.sm['selfdriveState']
        parked_active = state.alertStatus != log.SelfdriveState.AlertStatus.critical
        if not parked_active and getattr(state, 'alertType', '') == OEM_LDW_BSD_CRITICAL_ALERT:
          parked_active = not oem_ldw_bsd_critical_fresh(ui_state.sm, time.monotonic_ns())
      else:
        parked_active = not pv5_critical_alert_visible
    if parked_active:
      brightness = parked_brightness
    else:
      # Leave a dim Park override immediately when the request/ack is lost.
      if self._parked_brightness_active:
        self._brightness_filter.x = clipped_brightness
      brightness = round(self._brightness_filter.update(clipped_brightness))
    self._parked_brightness_active = parked_active
    # Keep the normal filter tracking its input so brightness can recover on the next frame.
    if pv5_critical_alert_visible:
      brightness = 100
    if not self._awake:
      brightness = 0

    if brightness != self._last_brightness:
      if self._brightness_thread is None or not self._brightness_thread.is_alive():
        self._brightness_thread = threading.Thread(target=HARDWARE.set_screen_brightness, args=(brightness,))
        self._brightness_thread.start()
        self._last_brightness = brightness

  def _parked_dashcam_screen_due(self, *, touched: bool, critical_alert_visible: bool | None) -> bool:
    sm = ui_state.sm
    if getattr(ui_state, 'park_offroad', False) and sm['deviceState'].pv5ParkOffroad:
      # The ignition remains live. Use the offroad touch timeout even after
      # selfdrived has exited; a gear change immediately wakes the display.
      self._parked_screen_timeout.update(0, 0)
      return not touched and not critical_alert_visible and time.monotonic() > self._interaction_time
    if ui_state.pv5_comma_brightness and getattr(ui_state, 'park_telemetry_only', False):
      # The manager already measured the 10 minutes. Touch wakes the display
      # for its normal interactive window without starting the cameras.
      self._parked_screen_timeout.update(0, 0)
      return (not touched and not critical_alert_visible and time.monotonic() > self._interaction_time
              and pv5_parked_dashcam.quiet_park_notice(sm['selfdriveState']))
    if (not ui_state.pv5_comma_brightness or not ui_state.parked_dashcam_screen_off_enabled
        or not ui_state.parked_dashcam_active or touched or critical_alert_visible
        or not stationary_park(sm['carState'])
        or not pv5_parked_dashcam.quiet_park_notice(sm['selfdriveState'])):
      return self._parked_screen_timeout.update(0, 0)
    # Python publishers use CLOCK_MONOTONIC. Use BOOTTIME for the lease itself
    # so a suspend counts as a gap even if the next messages are already fresh.
    source_now_ns = time.monotonic_ns()
    if not pv5_parked_dashcam.monitoring_pause_allowed(sm, source_now_ns):
      return self._parked_screen_timeout.update(0, 0)
    oldest_ns = min(sm.logMonoTime[k] for k in ('carState', 'carControl', 'selfdriveState', 'parkedDashcamState'))
    remaining_ns = oldest_ns + pv5_parked_dashcam.FRESH_NS - source_now_ns
    return self._parked_screen_timeout.update(charge_source_now_ns(), remaining_ns)

  def _update_wakefulness(self, pv5_critical_alert_visible: bool | None = None, *,
                         pv5_park_drive_preparing: bool = False):
    # Handle interactive timeout
    ignition_just_turned_off = not ui_state.ignition and self._ignition
    self._ignition = ui_state.ignition

    touched = any(ev.left_down for ev in gui_app.mouse_events)
    if ignition_just_turned_off or touched:
      self._reset_interactive_timeout()
      self._brightness_timer = 20

    interaction_timeout = time.monotonic() > self._interaction_time
    if interaction_timeout and not self._prev_timed_out:
      for callback in self._interactive_timeout_callbacks:
        callback()
    self._prev_timed_out = interaction_timeout

    park_screen_off = self._parked_dashcam_screen_due(touched=touched, critical_alert_visible=pv5_critical_alert_visible)
    self._set_awake(pv5_park_drive_preparing or ((ui_state.ignition or not interaction_timeout or PC) and not park_screen_off),
                    render_while_off=park_screen_off and not getattr(ui_state, 'park_telemetry_only', False) and gui_app.is_recording())

  def _set_awake(self, on: bool, *, render_while_off: bool = False):
    if on != self._awake:
      self._awake = on
      cloudlog.debug(f"setting display power {int(on)}")
      HARDWARE.set_display_power(on)
    render = on or render_while_off
    if render != self._rendering:
      self._rendering = render
      gui_app.set_should_render(render)


# Global instance
ui_state = UIState()
device = Device()
