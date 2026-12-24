import math
import time
import pyray as rl
from dataclasses import dataclass
from openpilot.common.constants import CV
from openpilot.common.hud_driving_feedback import STATIC_CAMERA_ASSET, STATIC_NOTICE_ASSET
from openpilot.common.jetlink_status import jetson_connection_state
from openpilot.common.pv5_charge_display import charge_source_now_ns
from openpilot.selfdrive.carrot.cruise_display import carrot_cruise_color
from openpilot.selfdrive.carrot.deceleration_source import deceleration_source_presentation
from openpilot.selfdrive.carrot.pv5_posted_speed_limit import current_posted_speed_limit_kph
from openpilot.selfdrive.ui.onroad.exp_button import ExpButton
from openpilot.selfdrive.ui.onroad.mounting_angle import MountingAngleDisplay
from openpilot.selfdrive.ui.onroad.pv5_driving_feedback import Pv5DrivingFeedbackOverlay
from openpilot.selfdrive.ui.onroad.pv5_model_label import driving_model_label, model_label_identities
from openpilot.selfdrive.ui.onroad.pv5_driving_view import (
  ACCENT, CAR_STATE_AGE, CONTROL_PAUSED_INK, DRIVING_HEADER_BASE_WIDTH, DRIVING_HEADER_HEIGHT, DRIVING_HEADER_WIDTH, MUTED, WHEEL_ANCHOR,
  CommaControlFeedback, CommaHealth, ControlStatus, DrivingView, bottom_bar_y,
  comma_control_status, format_pv5_clock, fresh_sample, layout_scale, render_bottom_bar, render_driving_header, render_parked_bar,
  vehicle_voltage_text,
)
from openpilot.common.pv5_nav_advisory import (
  RoadEdgeEstimateStability, advisory_text, pv5_nav_advisory,
)
from openpilot.selfdrive.ui.ui_state import ui_state, UIStatus
from openpilot.system.hardware.usbgpu import usbgpu_badge_state
from openpilot.system.ui.lib.application import gui_app, FontWeight
from openpilot.system.ui.lib.multilang import tr
from openpilot.system.ui.lib.text_measure import measure_text_cached
from openpilot.system.ui.lib.text_draw import draw_text_ui_style
from openpilot.system.ui.widgets import Widget
from openpilot.system.ui.lib.overlay_cache import OverlayLayer, DisplayClock

# Constants
SET_SPEED_NA = 255
JETSON_MODEL_OUTPUT_AGE = .35
KM_TO_MILE = 0.621371
CRUISE_DISABLED_CHAR = '–'
CRUISE_SPEED_ANIMATION_START = 120
CRUISE_SPEED_ANIMATION_MAX = 100
CRUISE_SPEED_ANIMATION_STEP = 12
CRUISE_SPEED_ANIMATION_START_SIZE = 300
HUD_PARAM_REFRESH_INTERVAL = 1.0
WEEKDAYS_KO = ("일", "월", "화", "수", "목", "금", "토")


@dataclass(frozen=True)
class UIConfig:
  header_height: int = 300
  border_size: int = 30
  button_size: int = 192
  set_speed_width_metric: int = 200
  set_speed_width_imperial: int = 172
  set_speed_height: int = 204
  wheel_icon_size: int = 144


@dataclass(frozen=True)
class FontSizes:
  current_speed: int = 176
  speed_unit: int = 66
  max_speed: int = 40
  set_speed: int = 90


@dataclass(frozen=True)
class Colors:
  WHITE = rl.WHITE
  DISENGAGED = rl.Color(145, 155, 149, 255)
  OVERRIDE = rl.Color(145, 155, 149, 255)  # Added
  ENGAGED = rl.Color(128, 216, 166, 255)
  DISENGAGED_BG = rl.Color(0, 0, 0, 153)
  OVERRIDE_BG = rl.Color(145, 155, 149, 204)
  ENGAGED_BG = rl.Color(128, 216, 166, 204)
  GREY = rl.Color(166, 166, 166, 255)
  DARK_GREY = rl.Color(114, 114, 114, 255)
  BLACK_TRANSLUCENT = rl.Color(0, 0, 0, 166)
  WHITE_TRANSLUCENT = rl.Color(255, 255, 255, 200)
  BORDER_TRANSLUCENT = rl.Color(255, 255, 255, 75)
  HEADER_GRADIENT_START = rl.Color(0, 0, 0, 114)
  HEADER_GRADIENT_END = rl.BLANK
  CARROT_GREEN = rl.Color(0, 203, 0, 255)
  BLACK_90 = rl.Color(0, 0, 0, 90)
  RED_180 = rl.Color(255, 0, 0, 180)
  GREEN_190 = rl.Color(0, 255, 0, 190)
  GREEN_200 = rl.Color(0, 255, 0, 200)
  GREEN_210 = rl.Color(0, 255, 0, 210)
  BLUE_210 = rl.Color(0, 120, 255, 210)
  VEHICLE_NAVI_LAVENDER = rl.Color(199, 125, 255, 230)
  RED_200 = rl.Color(255, 0, 0, 200)
  RED_210 = rl.Color(255, 0, 0, 210)
  YELLOW_210 = rl.Color(255, 255, 0, 210)
  WHITE_210 = rl.Color(255, 255, 255, 210)
  WHITE_220 = rl.Color(255, 255, 255, 220)
  TPMS_LOW = rl.Color(255, 90, 90, 220)
  ORANGE_200 = rl.Color(255, 165, 0, 200)
  ORANGE_230 = rl.Color(255, 165, 0, 230)
  EXTERNAL_NAVI_ORANGE = rl.Color(244, 172, 54, 230)
  RED_SOLID = rl.Color(255, 0, 0, 255)


UI_CONFIG = UIConfig()
FONT_SIZES = FontSizes()
COLORS = Colors()

@dataclass(frozen=True)
class SetSpeedOverrideState:
  active: bool
  speed_kph: float
  label: str
  speed_color_mode: int # 0: white, 1: eco green, 2: orange, 3: vehicle-navigation blue, 4: external-navigation green
  force_persist: bool


class SetSpeedOverride:

  def compute(self, sm, set_speed_kph: float) -> SetSpeedOverrideState:
    # 1) eco (highest)
    cruise_target = None
    try:
      cruise_target = float(sm['longitudinalPlan'].cruiseTarget)
    except Exception:
      cruise_target = None

    if cruise_target is not None and cruise_target > (set_speed_kph + 0.5):
      return SetSpeedOverrideState(
        active=True,
        speed_kph=cruise_target,
        label="eco",
        speed_color_mode=1,
        force_persist=True,   # eco 조건 유지되는 동안 계속 표시
      )

    # 2) apply_speed (desiredSpeed/source)
    desired_speed = None
    desired_source = ""
    try:
      desired_speed = float(sm['carrotMan'].desiredSpeed)
      desired_source = str(sm['carrotMan'].desiredSource or "")
    except Exception:
      desired_speed = None
      desired_source = ""

    if desired_speed is not None and 0 < desired_speed < 200 and desired_speed < set_speed_kph:
      label, speed_color_mode = deceleration_source_presentation(desired_source)
      return SetSpeedOverrideState(
        active=True,
        speed_kph=desired_speed,
        label=label,
        speed_color_mode=speed_color_mode,
        force_persist=True,   # 조건 유지되는 동안 계속 표시
      )

    # 3) default
    return SetSpeedOverrideState(
      active=False,
      speed_kph=set_speed_kph,
      label=tr("MAX"),
      speed_color_mode=0,
      force_persist=False,
    )


@dataclass
class SetSpeedFeedback:
  value: int | None = None
  metric: bool | None = None
  session: int | None = None
  stock: bool = False
  started: float = -math.inf
  changed: float = -math.inf
  direction: int = 0

  def update(self, value: int | None, metric: bool, session: int, now: float, visible: bool, *, stock: bool = False) -> tuple[float, int]:
    previous = self.value
    self.value = value if visible else None
    if self.value is None or previous is None or metric != self.metric or session != self.session or stock != self.stock:
      self.metric, self.session, self.stock = metric, session, stock
      self.started = self.changed = -math.inf
      self.direction = 0
    elif value != previous:
      # A held cruise button can repeat at half-second intervals.
      if now - self.changed > .55:
        self.started = now
      self.changed = now
      self.direction = 1 if value > previous else -1

    remaining = max(0., 1. - (now - self.started) / .8)
    return 1. + .20 * remaining ** 2, self.direction if now - self.changed < .8 else 0


class HudRenderer(Widget):
  def __init__(self):
    super().__init__()
    self._overlay = OverlayLayer(1)
    self._mounting_angle = MountingAngleDisplay()
    self._driving_feedback = Pv5DrivingFeedbackOverlay()
    if getattr(ui_state, 'pv5_comma_brightness', False):
      model_label_identities()  # Cache the installed model catalog before the first driving frame.
    self._pv5_edge_stability = RoadEdgeEstimateStability()
    self._clean_layout = None
    self.clean_layout_visible = False
    self.layout_selector_visible = False
    self._overlay_state = None
    self._display_clock = DisplayClock()
    self._blink_phase = 0.0
    self._cruise_speed_animation_started = 0.0
    self._set_speed_feedback = SetSpeedFeedback()
    self._control_feedback = CommaControlFeedback()
    self.is_cruise_set = False
    self.is_cruise_available = True
    self.set_speed = SET_SPEED_NA
    self.speed = 0.0
    self.v_ego_cluster_seen = False

    self._font_semi_bold = gui_app.font(FontWeight.SEMI_BOLD)
    self._font_bold = gui_app.font(FontWeight.BOLD)
    self._font_medium = gui_app.font(FontWeight.MEDIUM)
    self._font_display = gui_app.font(FontWeight.DISPLAY)

    self._exp_button = ExpButton(UI_CONFIG.button_size, UI_CONFIG.wheel_icon_size)

    self._txt_speed_bg = gui_app.texture('images/speed_bg.png')
    self._driving_feedback.camera_texture = gui_app.texture(STATIC_CAMERA_ASSET)
    self._driving_feedback.notice_texture = gui_app.texture(STATIC_NOTICE_ASSET)

    # traffic light icon들 이름은 실제 프로젝트 리소스 이름에 맞춰 수정 가능
    self._traffic_red_icon = gui_app.texture('images/traffic_red.png')
    self._traffic_green_icon = gui_app.texture('images/traffic_green.png')

    self._ic_turn_l = gui_app.texture('images/turn_l.png')
    self._ic_turn_r = gui_app.texture('images/turn_r.png')
    self._ic_lane_change_l = gui_app.texture('images/lane_change_l.png')
    self._ic_lane_change_r = gui_app.texture('images/lane_change_r.png')
    self._ic_turn_u = gui_app.texture('images/turn_u.png')

    self._set_speed_override = SetSpeedOverride()
    self._debug_speed_panel = False
    self._engaged = False

    # c3-wip cruise-speed animation: center popup -> left Carrot HUD target.
    self._cruise_speed_text_last = ""
    self._cruise_speed_animation_text = ""
    self._cruise_speed_animation_time = -1

    self._blink_timer = 0
    self._disp_timer = 0

    self._cpu_temp = 0.0
    self._cpu_usage = 0.0
    self._memory_usage = 0
    self._free_space = 0.0
    self._voltage = 0.0
    self._device_info_loaded = False
    self._device_info_recv_frames = (-1, -1)
    self._cpu_temp_text = "0°C"
    self._memory_usage_text = "0%"
    self._disk_usage_text = "100%"
    self._voltage_text = "0.0V"
    self._plot_renderer = PlotRenderer()
    self._round_box_rect = rl.Rectangle(0.0, 0.0, 0.0, 0.0)

    self._hud_params_next_refresh_time = 0.0
    self._show_device_state = 0
    self._show_date_time = 0
    self._show_tpms = 1
    self._show_plot_mode = 0
    self._longitudinal_personality = 7

    self._date_time_minute_key: tuple[int, int, int, int, int] | None = None
    self._date_time_text = ""
    self._pv5_clock_text = ""
    self._date_text = ""
    self._comma_health = CommaHealth()

  def _refresh_hud_params(self, now: float) -> None:
    if now < self._hud_params_next_refresh_time:
      return

    try:
      show_device_state = ui_state.params.get_int("ShowDeviceState")
      show_date_time = ui_state.params.get_int("ShowDateTime")
      show_tpms = ui_state.params.get_int("ShowTpms")
      show_plot_mode = ui_state.params.get_int("ShowPlotMode")
    except Exception:
      # Keep the last complete snapshot and retry on the next frame.
      return

    personality_read_failed = False
    try:
      longitudinal_personality = ui_state.params.get_int("LongitudinalPersonality")
    except Exception:
      # Preserve the legacy fallback (gap 8) and retry on the next frame.
      longitudinal_personality = 7
      personality_read_failed = True

    self._show_device_state = show_device_state
    self._show_date_time = show_date_time
    self._show_tpms = show_tpms
    self._show_plot_mode = show_plot_mode
    self._longitudinal_personality = longitudinal_personality
    self._hud_params_next_refresh_time = now if personality_read_failed else now + HUD_PARAM_REFRESH_INTERVAL

  def _update_state(self) -> None:
    """Update HUD state based on car state and controls state."""
    self._blink_phase = (self._blink_phase + self._display_clock.tick()) % 64
    self._blink_timer = int(self._blink_phase) % 16
    self._disp_timer = int(self._blink_phase)
    sm = ui_state.sm
    self._mounting_angle.update(ui_state)
    device_info_recv_frames = (sm.recv_frame["deviceState"], sm.recv_frame["peripheralState"])
    if not self._device_info_loaded or device_info_recv_frames != self._device_info_recv_frames:
      self._update_device_info()
      if self._device_info_loaded:
        self._device_info_recv_frames = device_info_recv_frames

    if sm.recv_frame["carState"] < ui_state.started_frame:
      self.is_cruise_set = False
      self.set_speed = SET_SPEED_NA
      self.speed = 0.0
      return

    controls_state = sm['controlsState']
    car_state = sm['carState']

    v_cruise_cluster = car_state.vCruiseCluster
    self.set_speed = (
      controls_state.deprecated.vCruise if v_cruise_cluster == 0.0 else v_cruise_cluster
    )
    self.is_cruise_set = 0 < self.set_speed < SET_SPEED_NA
    self.is_cruise_available = self.set_speed != -1

    #if self.is_cruise_set and not ui_state.is_metric:
    #  self.set_speed *= KM_TO_MILE

    self._engaged = sm['selfdriveState'].enabled
    display_speed = self.set_speed * (1.0 if ui_state.is_metric else KM_TO_MILE)
    self._update_cruise_speed_animation(str(int(round(display_speed))) if self._engaged and self.is_cruise_set else "--")

    v_ego_cluster = car_state.vEgoCluster
    self.v_ego_cluster_seen = self.v_ego_cluster_seen or v_ego_cluster != 0.0
    v_ego = v_ego_cluster if self.v_ego_cluster_seen else car_state.vEgo
    speed_conversion = CV.MS_TO_KPH if ui_state.is_metric else CV.MS_TO_MPH
    self.speed = max(0.0, v_ego * speed_conversion)

  def set_driving_feedback_mode(self, large: bool, warning: bool) -> None:
    self._driving_feedback.large = large
    self._driving_feedback.warning = warning

  def set_clean_layout(self, layout) -> None:
    if (self._clean_layout is None) != (layout is None):
      self._overlay.release_during_frame()
      self._set_speed_feedback = SetSpeedFeedback()
      self._control_feedback = CommaControlFeedback()
      self._cruise_speed_animation_time = -1
      if layout is None:
        self._exp_button.pv5_wheel_color = None
        self._exp_button.pv5_pressed = False
        self._exp_button.set_enabled(True)
    self._clean_layout = layout

  def _render(self, rect: rl.Rectangle) -> None:
    """Render HUD elements to the screen."""
    self.clean_layout_visible = self.layout_selector_visible = False
    info_bar_only = self._clean_layout is not None and self._clean_layout.info_bar_only
    now = time.monotonic()
    self._refresh_hud_params(now)
    self._plot_renderer.update(0 if info_bar_only else self._show_plot_mode)
    if self._clean_layout is not None:
      self._draw_clean_layout(rect, now)
    else:
      state = self._overlay_state
      key = (state.key if state else None, self._blink_timer <= 8, self._disp_timer < 32, self._show_plot_mode,
             self._mounting_angle.visible, self._mounting_angle.valid, self._mounting_angle.value,
             self._mounting_angle.suppressed)
      self._overlay.draw(rect, self._paint, key, enabled=state is not None and state.enabled,
                         urgent=state is not None and state.urgent)
      button_x = rect.x + rect.width - UI_CONFIG.border_size - UI_CONFIG.button_size
      button_y = rect.y + UI_CONFIG.border_size
      suspend_touch = getattr(self, 'pv5_touch_suspended', False)
      if suspend_touch:
        self._exp_button.set_enabled(False)
      self._exp_button.render(rl.Rectangle(button_x, button_y, UI_CONFIG.button_size, UI_CONFIG.button_size))
      if suspend_touch:
        self._exp_button.set_enabled(True)
      self._driving_feedback.draw(rect, self._font_display, ui_state, right_reserved=280 if self._show_tpms in (2, 3) else 0)
      self._draw_cruise_speed_animation(rect)
      self._draw_pv5_nav_advisory(rect, None, now)
    from openpilot.common.indicator_display import draw as draw_indicator
    badge_width = min(500, rect.width * .62)
    draw_indicator(rect.x + (rect.width-badge_width)/2, rect.y+rect.height*.16,
                   badge_width, self._font_display, 26 if rect.width > 1200 else 19)
    top_reserved = DRIVING_HEADER_HEIGHT * layout_scale(rect) if self.clean_layout_visible and not self._clean_layout.selector_pinned else 0.
    self._driving_feedback.draw_popup(rect, self._font_display, ui_state,
                                      self.set_speed if self._engaged and self.is_cruise_set else None, top_reserved=top_reserved)

  def _draw_pv5_nav_advisory(self, rect, car_state, now: float) -> None:
    cp = getattr(ui_state, "CP", None)
    if cp is None or cp.notCar or cp.carFingerprint != "KIA_PV5":
      return
    is_onroad = getattr(ui_state, "is_onroad", None)
    if not callable(is_onroad) or not is_onroad() or getattr(self._driving_feedback, "warning", False):
      return
    selected_view = getattr(self._clean_layout, "selected", None)
    if selected_view in (DrivingView.MAP, DrivingView.SUMMARY, DrivingView.PARKED):
      return
    if getattr(ui_state, "parked_dashcam_active", False) or getattr(ui_state, "charge_dashcam_active", False):
      return
    sm = getattr(ui_state, "sm", None)
    if sm is None or not hasattr(sm, "seen") or "carState" not in sm.seen or "modelV2" not in sm.seen:
      return
    if car_state is None:
      car_state = fresh_sample(sm, "carState", ui_state.started_frame, now, CAR_STATE_AGE)
    if (car_state is None or not car_state.canValid or car_state.canTimeout
        or str(getattr(car_state, "gearShifter", "")).lower() == "park"):
      return
    edge_stability = getattr(self, "_pv5_edge_stability", None)
    if edge_stability is None:
      self._pv5_edge_stability = edge_stability = RoadEdgeEstimateStability()
    model = fresh_sample(sm, "modelV2", ui_state.started_frame, now, JETSON_MODEL_OUTPUT_AGE)
    model_stamp = getattr(sm, "logMonoTime", {})
    advisory = pv5_nav_advisory(
      car_state, model, charge_source_now_ns(), is_real_pv5=True, car_fresh=True,
      model_fresh=model is not None,
      model_stamp_ns=int(model_stamp.get("modelV2", 0)) if hasattr(model_stamp, "get") else 0,
      edge_stability=edge_stability,
    )
    text = advisory_text(advisory, metric=ui_state.is_metric)
    if not text:
      return
    scale = layout_scale(rect)
    font_size = 23 * scale
    padding_x, padding_y = 16 * scale, 10 * scale
    max_width = max(0.0, rect.width * .68 - 2 * padding_x)
    text = self._fit_hud_advisory_text(text, self._font_display, font_size, max_width)
    if not text:
      return
    text_width = rl.measure_text_ex(self._font_display, text, font_size, 0).x
    width = text_width + 2 * padding_x
    height = 40 * scale
    x = rect.x + 34 * scale
    y = rect.y + 110 * scale
    rl.draw_rectangle_rounded(rl.Rectangle(x, y, width, height), .24, 6, rl.Color(8, 18, 25, 222))
    draw_text_ui_style(text, x + padding_x, y + padding_y, font_size, rl.WHITE,
                       font=self._font_display, border_width=0, shadow_offset=0,
                       align="left_top", y_offset=0)


  def _fit_hud_advisory_text(self, text, font, font_size, max_width):
    if rl.measure_text_ex(font, text, font_size, 0).x <= max_width:
      return text
    suffix = "…"
    low, high = 0, len(text)
    while low < high:
      middle = (low + high + 1) // 2
      candidate = text[:middle].rstrip() + suffix
      if rl.measure_text_ex(font, candidate, font_size, 0).x <= max_width:
        low = middle
      else:
        high = middle - 1
    return (text[:low].rstrip() + suffix) if low else ""

  def _draw_clean_layout(self, rect: rl.Rectangle, now: float) -> None:
    self.clean_layout_visible = True
    sm, started_frame = ui_state.sm, ui_state.started_frame
    car_state = fresh_sample(sm, 'carState', started_frame, now, CAR_STATE_AGE)
    selfdrive_state = fresh_sample(sm, 'selfdriveState', started_frame, now, .5)
    car_control = fresh_sample(sm, 'carControl', started_frame, now, .3)
    self._refresh_date_time_text(time.localtime())
    metric = ui_state.is_metric
    can_valid = car_state is not None and car_state.canValid and not car_state.canTimeout
    speed = str(round(self.speed)) if can_valid and math.isfinite(self.speed) else '--'
    unit = 'km/h' if metric else 'mph'
    lateral, longitudinal = comma_control_status(car_state, car_control, selfdrive_state, ui_state.CP, now)
    set_value = None
    if longitudinal == ControlStatus.STOCK:
      stock_kph = car_state.cruiseState.speed * CV.MS_TO_KPH
      if 0 < stock_kph < SET_SPEED_NA:
        set_value = round(stock_kph * (1.0 if metric else KM_TO_MILE))
    elif longitudinal != ControlStatus.UNKNOWN and selfdrive_state is not None and selfdrive_state.enabled:
      set_kph = car_state.vCruiseCluster
      if set_kph == 0.:
        controls = fresh_sample(sm, 'controlsState', started_frame, now, .3)
        set_kph = controls.deprecated.vCruise if controls is not None else 0.
      if 0 < set_kph < SET_SPEED_NA:
        set_value = round(set_kph * (1.0 if metric else KM_TO_MILE))
    set_speed = '--' if set_value is None else str(set_value)
    parked = self._clean_layout.selector_pinned
    self.layout_selector_visible = not self._driving_feedback.warning
    if not self.layout_selector_visible:
      self._clean_layout.close_selector()
    feedback_visible = self.layout_selector_visible and not parked and can_valid
    control_status = (lateral, longitudinal)
    control_pulse = self._control_feedback.update(control_status, started_frame, now, feedback_visible)
    speed_scale, speed_direction = self._set_speed_feedback.update(
      set_value, metric, started_frame, now, feedback_visible, stock=longitudinal == ControlStatus.STOCK,
    )
    if parked:
      steer = self._driving_feedback.sample(ui_state, now).steer
      render_parked_bar(rect, self._font_display, self._pv5_clock_text, speed, unit, set_speed, steer)
    else:
      health = self._comma_health.sample(sm, now)
      jetlink_snapshot = getattr(ui_state, 'jetlink_status_snapshot', None)
      model_output_fresh = (jetlink_snapshot is not None
                            and fresh_sample(sm, 'modelV2', started_frame, now, JETSON_MODEL_OUTPUT_AGE) is not None
                            and not ui_state.parked_dashcam_active)
      jetson_status = jetson_connection_state(jetlink_snapshot, now, model_output_fresh=model_output_fresh)
      model_label = driving_model_label(jetlink_snapshot, now, model_output_fresh=model_output_fresh,
                                        jetson_status=jetson_status, usbgpu_active=getattr(ui_state, 'usbgpu_active', False))
      posted_limit = None
      if can_valid and car_state.gearShifter == 'drive':
        posted_limit = current_posted_speed_limit_kph(sm, int(now * 1e9))
        if posted_limit is not None and not metric:
          posted_limit = round(posted_limit * KM_TO_MILE)
      voltage = vehicle_voltage_text(car_state, charge_source_now_ns()) if can_valid else '--'
      render_driving_header(rect, self._font_display, self._pv5_clock_text, health, jetson_status, self.layout_selector_visible,
                            getattr(self._clean_layout, 'model_nav_labels', None), vehicle_voltage=voltage, model_label=model_label)
      self._draw_pv5_nav_advisory(rect, car_state, now)
      render_bottom_bar(rect, self._font_display, speed, unit, set_speed, control_status,
                        posted_limit=posted_limit,
                        control_pulse=control_pulse, set_speed_scale=speed_scale, set_speed_direction=speed_direction)
    scale = layout_scale(rect)
    size = (92 if parked else 68) * scale
    center_x = rect.x + (rect.width - 75 * scale if parked else WHEEL_ANCHOR * rect.width)
    center_y = bottom_bar_y(rect) if parked else rect.y + 53 * scale
    wheel_color = ACCENT if lateral == ControlStatus.COMMA else CONTROL_PAUSED_INK if lateral == ControlStatus.PAUSED else MUTED
    self._exp_button.pv5_wheel_color = None if parked else wheel_color
    wheel_rect = rl.Rectangle(center_x - size / 2, center_y - size / 2, size, size)
    route_touch = getattr(self, 'pv5_touch_handler', None)
    visible = self.layout_selector_visible
    pressed = tapped = False
    if route_touch is not None:
      # The parent owns the primary pointer before the widget can act on raw events.
      pressed, tapped = route_touch(rect, wheel_rect if visible else None, visible, now)
    if visible and (self._clean_layout.selector_pinned or self._clean_layout.menu_open(now)):
      self._clean_layout.draw_selector(rect, self._font_display)
    self._exp_button.pv5_pressed = pressed
    self._exp_button.set_enabled(route_touch is None and visible)
    self._exp_button.render(wheel_rect)
    if tapped:
      self._exp_button.activate()
    if parked and car_control is not None and car_control.latActive:
      rl.draw_ring(rl.Vector2(center_x, center_y), size / 2 - 3 * scale, size / 2, 0, 360, 40, COLORS.ENGAGED)

    if self._clean_layout.info_bar_only:
      if not self._driving_feedback.warning:
        self._draw_egpu_badge(rect, warnings_only=True, compact_jetson=True)
      return

    self._plot_renderer.paint(rect, self._font_display)
    self._draw_mounting_angle(rect)
    self._draw_egpu_badge(rect, compact_jetson=not parked)
    self._draw_carrot_traffic_light(int(rect.x + 70 * scale), int(rect.y + rect.height - 235 * scale - 270))
    if car_state is not None and self._show_tpms in (1, 2, 3):
      tpms = car_state.tpms
      self._draw_tpms_values(rect.x + rect.width - 115, rect.y + 122, 68, tpms.fl, tpms.fr, tpms.rl, tpms.rr)

  def _paint(self, rect: rl.Rectangle) -> None:

    # Draw the header background
    rl.draw_rectangle_gradient_v(
      int(rect.x),
      int(rect.y),
      int(rect.width),
      UI_CONFIG.header_height,
      COLORS.HEADER_GRADIENT_START,
      COLORS.HEADER_GRADIENT_END,
    )

    if self.is_cruise_available:
      self._draw_set_speed_carrot(rect)

    #self._draw_current_speed(rect)

    self._plot_renderer.paint(rect, self._font_display)

    self._draw_date_time(rect)
    self._draw_mounting_angle(rect)
    self._draw_tpms(rect)
    self._draw_egpu_badge(rect)

  def _draw_mounting_angle(self, rect: rl.Rectangle) -> None:
    display = self._mounting_angle
    if not display.visible or display.suppressed or rect.width < 1000 or rect.height < 600:
      return
    text = f"{tr('Mounting angle')}: {display.value}"
    font_size = 28
    size = measure_text_cached(self._font_display, text, font_size)
    width, height = size.x + 28, size.y + 16
    # Below the clock/date and clear of the speed/device panel. Shorter views
    # use the space to its right; existing HUD/driver-warning geometry stays put.
    left = 30 if rect.height >= 850 else min(520, rect.width - width - 30)
    badge = rl.Rectangle(rect.x + left, rect.y + 218, width, height)
    rl.draw_rectangle_rounded(badge, 0.25, 8, rl.Color(0, 0, 0, 180))
    color = COLORS.WHITE_220 if display.valid else COLORS.GREY
    rl.draw_text_ex(self._font_display, text, rl.Vector2(badge.x + 14, badge.y + 8), font_size, 0, color)

  def user_interacting(self) -> bool:
    return self._exp_button.is_pressed

  def _draw_egpu_badge(self, rect: rl.Rectangle, *, warnings_only: bool = False, compact_jetson: bool = False) -> None:
    # Keep runtime state visible while the shared USB hub re-enumerates; a
    # transient missing sysfs sample must not hide loading or failure details.
    if not (getattr(ui_state, 'jetlink_badge', None) or getattr(ui_state, 'usbgpu_delivery_badge', None) or
            ui_state.usbgpu_present or ui_state.usbgpu_active or
            ui_state.usbgpu_loading or ui_state.usbgpu_startup_failed):
      return

    state = usbgpu_badge_state(ui_state.usbgpu_compiled, ui_state.usbgpu_loading,
                               ui_state.usbgpu_active, ui_state.usbgpu_startup_failed,
                               ui_state.usbgpu_compile_pending)
    text = "eGPU REBOOT" if state == "compile_pending" else "eGPU ERROR" if state == "error" else "eGPU"
    if (getattr(ui_state, "usbgpu_delivery_badge", None) and
        not (ui_state.usbgpu_active or ui_state.usbgpu_loading or ui_state.usbgpu_startup_failed)):
      text, state = ui_state.usbgpu_delivery_badge
    if getattr(ui_state, 'jetlink_badge', None) and not ui_state.usbgpu_active:
      text, state = ui_state.jetlink_badge
    if getattr(ui_state, 'usbgpu_recovery_badge', None) and not ui_state.usbgpu_active:
      text, state = ui_state.usbgpu_recovery_badge
    if warnings_only and state != 'error':
      return
    if compact_jetson and state in ('ready', 'active') and text.startswith('jetSON'):
      return  # The compact header already shows the normal Jetson session.
    color = {
      "active": COLORS.GREEN_210,
      "loading": COLORS.YELLOW_210,
      "error": COLORS.RED_210,
      "compile_pending": COLORS.ORANGE_230,
      "not_compiled": COLORS.ORANGE_230,
      "ready": COLORS.WHITE_210,
    }[state]
    font = gui_app.font(FontWeight.DISPLAY) if not text.isascii() else self._font_semi_bold
    font_size = 30 if not text.isascii() else 38
    text_size = measure_text_cached(font, text, font_size)
    pad_x, pad_y = 18, 8
    badge_w = text_size.x + pad_x * 2
    exp_button_left = rect.x + rect.width - UI_CONFIG.border_size - UI_CONFIG.button_size
    badge = rl.Rectangle(
      exp_button_left - badge_w - 24,
      rect.y + 24,
      badge_w,
      text_size.y + pad_y * 2,
    )
    if compact_jetson:
      scale = layout_scale(rect)
      layout = getattr(self, '_clean_layout', None)
      header_width = DRIVING_HEADER_WIDTH if getattr(layout, 'model_nav_labels', None) else DRIVING_HEADER_BASE_WIDTH
      if badge.x < rect.x + (39 + header_width) * scale:
        badge.y = rect.y + DRIVING_HEADER_HEIGHT * scale
    rl.draw_rectangle_rounded(badge, 0.35, 8, rl.Color(0, 0, 0, 150))
    rl.draw_rectangle_rounded_lines_ex(badge, 0.35, 8, 3, color)
    rl.draw_text_ex(
      font,
      text,
      rl.Vector2(badge.x + pad_x, badge.y + pad_y),
      font_size,
      0,
      color,
    )

  def _draw_set_speed(self, rect: rl.Rectangle) -> None:
    """Draw the MAX speed indicator box."""
    set_speed_width = UI_CONFIG.set_speed_width_metric if ui_state.is_metric else UI_CONFIG.set_speed_width_imperial
    x = rect.x + 60 + (UI_CONFIG.set_speed_width_imperial - set_speed_width) // 2
    y = rect.y + 45

    set_speed_rect = rl.Rectangle(x, y, set_speed_width, UI_CONFIG.set_speed_height)
    rl.draw_rectangle_rounded(set_speed_rect, 0.35, 10, COLORS.BLACK_TRANSLUCENT)
    rl.draw_rectangle_rounded_lines_ex(set_speed_rect, 0.35, 10, 6, COLORS.BORDER_TRANSLUCENT)

    max_color = COLORS.GREY
    set_speed_color = COLORS.DARK_GREY
    if self.is_cruise_set:
      set_speed_color = COLORS.WHITE
      if ui_state.status == UIStatus.ENGAGED:
        max_color = COLORS.ENGAGED
      elif ui_state.status == UIStatus.DISENGAGED:
        max_color = COLORS.DISENGAGED
      elif ui_state.status == UIStatus.OVERRIDE:
        max_color = COLORS.OVERRIDE

    max_text = tr("MAX")
    max_text_width = measure_text_cached(self._font_semi_bold, max_text, FONT_SIZES.max_speed).x
    rl.draw_text_ex(
      self._font_semi_bold,
      max_text,
      rl.Vector2(x + (set_speed_width - max_text_width) / 2, y + 27),
      FONT_SIZES.max_speed,
      0,
      max_color,
    )

    set_speed_text = CRUISE_DISABLED_CHAR if not self.is_cruise_set else str(round(self.set_speed))
    speed_text_width = measure_text_cached(self._font_bold, set_speed_text, FONT_SIZES.set_speed).x
    rl.draw_text_ex(
      self._font_bold,
      set_speed_text,
      rl.Vector2(x + (set_speed_width - speed_text_width) / 2, y + 77),
      FONT_SIZES.set_speed,
      0,
      set_speed_color,
    )

  def _draw_current_speed(self, rect: rl.Rectangle) -> None:
    """Draw the current vehicle speed and unit."""
    speed_text = str(round(self.speed))
    speed_text_size = measure_text_cached(self._font_bold, speed_text, FONT_SIZES.current_speed)
    speed_pos = rl.Vector2(rect.x + rect.width / 2 - speed_text_size.x / 2, 180 - speed_text_size.y / 2)
    rl.draw_text_ex(self._font_bold, speed_text, speed_pos, FONT_SIZES.current_speed, 0, COLORS.WHITE)

    unit_text = tr("km/h") if ui_state.is_metric else tr("mph")
    unit_text_size = measure_text_cached(self._font_medium, unit_text, FONT_SIZES.speed_unit)
    unit_pos = rl.Vector2(rect.x + rect.width / 2 - unit_text_size.x / 2, 290 - unit_text_size.y / 2)
    rl.draw_text_ex(self._font_medium, unit_text, unit_pos, FONT_SIZES.speed_unit, 0, COLORS.WHITE_TRANSLUCENT)

  def _draw_round_box(self, x, y, w, h, fill_color,
                      line_color=None,
                      roundness=0.25,
                      segments=8,
                      line_thickness=2):
    rect = self._round_box_rect
    rect.x = float(x)
    rect.y = float(y)
    rect.width = float(w)
    rect.height = float(h)
    rl.draw_rectangle_rounded(rect, roundness, segments, fill_color)
    if line_color is not None and line_thickness > 0:
      rl.draw_rectangle_rounded_lines_ex(rect, roundness, segments, float(line_thickness), line_color)


  def _draw_texture_rect(self, tex, x, y, w, h, tint=rl.WHITE):
    if tex is None:
      return
    rl.draw_texture_pro(
      tex,
      rl.Rectangle(0, 0, float(tex.width), float(tex.height)),
      rl.Rectangle(float(x), float(y), float(w), float(h)),
      rl.Vector2(0, 0),
      0.0,
      tint,
    )

  def _get_gear_text(self) -> str:
    sm = ui_state.sm

    try:
      car_state = sm["carState"]
      gear = car_state.gearShifter
    except Exception:
      return "R"

    # cereal enum → 문자열 변환
    try:
      gear_name = str(gear).split('.')[-1]
    except Exception:
      gear_name = str(gear)

    # DRIVE 처리
    if "DRIVE" in gear_name.upper():
      try:
        step = int(car_state.gearStep)
        if step > 0:
          return str(step)
        else:
          return "D"
      except Exception:
        return "D"

    if "PARK" in gear_name.upper():
      return "P"

    if "REVERSE" in gear_name.upper():
      return "R"

    if "NEUTRAL" in gear_name.upper():
      return "N"

    if "SPORT" in gear_name.upper():
      return "S"

    if "LOW" in gear_name.upper():
      return "L"

    if "BRAKE" in gear_name.upper():
      return "B"

    if "ECO" in gear_name.upper():
      return "E"

    if "UNKNOWN" in gear_name.upper():
      return "U"

    return "M"

  def _get_cruise_gap(self) -> int:
    return int(self._longitudinal_personality) + 1

  def _get_driving_mode_text_and_color(self) -> tuple[str, rl.Color]:
    try:
      mode_val = int(ui_state.sm["longitudinalPlan"].myDrivingMode)
    except Exception:
      return "", COLORS.WHITE_TRANSLUCENT

    if mode_val == 1:   # eco
      return tr("eco"), COLORS.GREEN_200
    if mode_val == 2:   # safe
      return tr("safe"), COLORS.ORANGE_200
    if mode_val == 3:   # normal
      return tr("norm"), COLORS.WHITE_TRANSLUCENT
    if mode_val == 4:   # high
      return tr("high"), COLORS.RED_200

    return "", COLORS.WHITE_TRANSLUCENT

  def _update_device_info(self):
    sm = ui_state.sm
    loaded = True

    self._cpu_temp = 0.0
    self._cpu_usage = 0.0
    self._memory_usage = 0
    self._free_space = 0.0
    self._voltage = 0.0
    #self._plot_renderer = None

    try:
      device_state = sm["deviceState"]
      self._free_space = float(device_state.freeSpacePercent)
      self._memory_usage = int(device_state.memoryUsagePercent)

      try:
        cpu_temps = list(device_state.cpuTempC)
        if len(cpu_temps) > 0:
          self._cpu_temp = sum(cpu_temps) / len(cpu_temps)
      except Exception:
        loaded = False

      try:
        cpu_usages = [float(v) for v in device_state.cpuUsagePercent if float(v) > 0]
        if len(cpu_usages) > 0:
          self._cpu_usage = sum(cpu_usages) / len(cpu_usages)
      except Exception:
        loaded = False
    except Exception:
      loaded = False

    try:
      peripheral_state = sm["peripheralState"]
      self._voltage = float(peripheral_state.voltage) / 1000.0
    except Exception:
      loaded = False

    self._cpu_temp_text = f"{self._cpu_temp:.0f}°C"
    self._memory_usage_text = f"{self._memory_usage}%"
    self._disk_usage_text = f"{100 - self._free_space:.0f}%"
    self._voltage_text = f"{self._voltage:.1f}V"
    self._device_info_loaded = loaded

  def _get_active_carrot(self) -> int:
    try:
      return int(ui_state.sm["carrotMan"].activeCarrot)
    except Exception:
      return 0


  def _get_nav_path_vertex_count(self) -> int:
    try:
      return int(ui_state.sm["carrotMan"].navPathVertexCount)
    except Exception:
      return 0


  def _get_traffic_state(self) -> int:
    try:
      return int(ui_state.sm["carrotMan"].trafficState)
    except Exception:
      return 0


  def _get_traffic_state_carrot(self) -> int:
    try:
      return int(ui_state.sm["carrotMan"].trafficStateCarrot)
    except Exception:
      return 0


  def _get_speed_limit_info(self) -> tuple[int, int, int]:
    """
    return:
      x_spd_limit, x_sign_type, road_limit_speed
    """
    try:
      cm = ui_state.sm["carrotMan"]
    except Exception:
      return 0, 0, 0

    try:
      x_spd_limit = int(cm.xSpdLimit)
    except Exception:
      x_spd_limit = 0

    try:
      x_sign_type = int(cm.xSignType)
    except Exception:
      x_sign_type = 0

    try:
      road_limit_speed = int(cm.nRoadLimitSpeed)
    except Exception:
      road_limit_speed = 0

    return x_spd_limit, x_sign_type, road_limit_speed


  def _gps_has_fix(self) -> bool:
    sm = ui_state.sm

    try:
      return bool(sm["gpsLocationExternal"].hasFix)
    except Exception:
      pass

    try:
      return bool(sm["gpsLocation"].hasFix)
    except Exception:
      pass

    return False

  def _draw_carrot_traffic_light(self, bx: int, by: int):
    from openpilot.selfdrive.ui.signal_status import signal_detection_paused, draw_signal_pause, draw_signal_assist
    if signal_detection_paused(ui_state.sm):
      draw_signal_pause(bx, by + 270, 32)
      return
    traffic_state = self._get_traffic_state()
    traffic_state_carrot = self._get_traffic_state_carrot()

    icon_size = 64
    red_light = traffic_state == 1
    green_light = traffic_state == 2

    icon_red = icon_size
    icon_green = icon_size

    if traffic_state_carrot == 1:
      red_light = True
      icon_red = int(icon_red * 1.5)
    elif traffic_state_carrot == 2:
      green_light = True
      icon_green = int(icon_green * 1.5)

    x = bx
    y = by + 270

    if red_light:
      self._draw_texture_rect(self._traffic_red_icon, x - icon_red / 2, y - icon_red / 2, icon_red, icon_red)
    elif green_light:
      self._draw_texture_rect(self._traffic_green_icon, x - icon_green / 2, y - icon_green / 2, icon_green, icon_green)
    draw_signal_assist(ui_state.sm, x, y, max(icon_red, icon_green) / 2)

  def _draw_carrot_speed_panel(self, bx: int, by: int):
    sm = ui_state.sm
    ov = self._set_speed_override.compute(sm, float(self.set_speed))

    self._draw_texture_rect(self._txt_speed_bg, bx - 100, by - 60, 350, 150)

    cur_speed_int = 123 if self._debug_speed_panel else int(round(self.speed))
    cur_text = str(cur_speed_int)

    draw_text_ui_style(
      cur_text, bx, by + 50, 120, rl.WHITE,
      font=self._font_display,
      border_width=3.0,
      shadow_offset=8.0,
      align="center_bottom",
    )

    if self._engaged and self.is_cruise_set:
      set_speed = float(self.set_speed)
      if not ui_state.is_metric:
        set_speed *= KM_TO_MILE
      cruise_text = str(int(round(set_speed)))
    else:
      cruise_text = "--"

    draw_text_ui_style(
      cruise_text, bx + 170, by + 15, 60, COLORS.CARROT_GREEN,
      font=self._font_display,
      border_width=1.0,
      shadow_offset=5.0,
      align="center_bottom",
    )

    if ov.active:
      ov_speed = float(ov.speed_kph)
      if not ui_state.is_metric:
        ov_speed *= KM_TO_MILE
      ov_text = str(int(round(ov_speed)))
      ov_label = ov.label

      if ov.speed_color_mode == 1:
        ov_color = rl.GREEN
      elif ov.speed_color_mode == 2:
        ov_color = COLORS.ORANGE_230
      elif ov.speed_color_mode == 3:
        ov_color = COLORS.VEHICLE_NAVI_LAVENDER
      elif ov.speed_color_mode == 4:
        ov_color = COLORS.EXTERNAL_NAVI_ORANGE
      else:
        ov_color = rl.GREEN

      if self._debug_speed_panel:
        ov_text = "111"
        ov_label = "vturn"

      draw_text_ui_style(
        ov_text, bx + 250, by - 50 + 5, 50, ov_color,
        font=self._font_display,
        border_width=1.0,
        shadow_offset=5.0,
        align="center_bottom",
      )

      draw_text_ui_style(
        ov_label, bx + 250, by - 100, 30, ov_color,
        font=self._font_display,
        border_width=1.0,
        shadow_offset=5.0,
        align="center_bottom",
      )


  def _update_cruise_speed_animation(self, cruise_text: str) -> None:
    if self._cruise_speed_text_last != cruise_text:
      self._cruise_speed_text_last = cruise_text
      if cruise_text == "--":
        return
      self._cruise_speed_animation_text = cruise_text
      self._cruise_speed_animation_time = CRUISE_SPEED_ANIMATION_START
      self._cruise_speed_animation_started = time.monotonic()

  def _draw_cruise_speed_animation(self, rect: rl.Rectangle) -> None:
    if self._cruise_speed_animation_time <= 0 or not self._cruise_speed_animation_text:
      return

    elapsed = time.monotonic() - self._cruise_speed_animation_started
    self._cruise_speed_animation_time = max(0.0, CRUISE_SPEED_ANIMATION_START - CRUISE_SPEED_ANIMATION_STEP * (1.0 + elapsed * 20.0))
    if elapsed >= 0.5:
      return
    animation_time = self._cruise_speed_animation_time
    interpolation_time = min(animation_time, CRUISE_SPEED_ANIMATION_MAX)

    start_x = rect.x + rect.width / 2.0
    start_y = rect.y + rect.height - 400.0
    target_x = rect.x + 140.0 + 170.0
    target_y = rect.y + rect.height - 230.0 + 15.0
    target_size = 60

    x = int((start_x * interpolation_time + target_x * (CRUISE_SPEED_ANIMATION_MAX - interpolation_time)) /
            CRUISE_SPEED_ANIMATION_MAX)
    y = int((start_y * interpolation_time + target_y * (CRUISE_SPEED_ANIMATION_MAX - interpolation_time)) /
            CRUISE_SPEED_ANIMATION_MAX)
    font_size = int((CRUISE_SPEED_ANIMATION_START_SIZE * interpolation_time +
                     target_size * (CRUISE_SPEED_ANIMATION_MAX - interpolation_time)) /
                    CRUISE_SPEED_ANIMATION_MAX)

    if animation_time >= CRUISE_SPEED_ANIMATION_MAX:
      border_width = 9.0
      shadow_offset = 8.0
    else:
      border_width = 3.0
      shadow_offset = 0.0

    draw_text_ui_style(
      self._cruise_speed_animation_text,
      x,
      y,
      font_size,
      COLORS.CARROT_GREEN,
      font=self._font_display,
      border_width=border_width,
      shadow_offset=shadow_offset,
      align="center_bottom",
    )

  def _draw_carrot_lower_status(self, bx: int, by: int):
    cruise_color = None if self._debug_speed_panel else carrot_cruise_color(ui_state.sm)
    if self._debug_speed_panel:
      mode_text, mode_color = "safe", COLORS.ORANGE_230
    elif cruise_color is not None:
      mode_text, mode_color = "Carrot", COLORS.BLACK_TRANSLUCENT
    else:
      mode_text, mode_color = self._get_driving_mode_text_and_color()

    # driving mode
    if mode_text:
      dx = bx - 50
      dy = by + 175

      self._draw_round_box(
        dx - 55, dy - 38, 110, 48,
        mode_color,
        line_color=rl.WHITE,
        roundness=0.25,
        segments=8,
        line_thickness=2,
      )

      draw_text_ui_style(
        mode_text, dx, dy - 2, 28 if cruise_color else 32, rl.Color(*cruise_color) if cruise_color else rl.WHITE,
        font=self._font_display,
        border_width=2.0,
        shadow_offset=4.0,
        align="center_bottom",
      )

      if self._gps_has_fix():
        draw_text_ui_style(
          "GPS", dx, dy - 45, 30, rl.GREEN,
          font=self._font_display,
          border_width=2.0,
          shadow_offset=4.0,
          align="center_bottom",
        )

    # gap number
    gap = self._get_cruise_gap()
    draw_text_ui_style(
      str(gap), bx + 220, by + 77, 40, rl.WHITE,
      font=self._font_display,
      border_width=2.0,
      shadow_offset=4.0,
      align="center_bottom",
    )

    # gap bars
    dx = bx + 270
    dy = by + 185
    ddy = 80.0 / 4.0
    for i in range(max(0, min(gap, 4))):
      self._draw_round_box(
        dx,
        dy - ddy * (i + 1) + 2,
        70,
        ddy - 2,
        COLORS.GREEN_210,
        line_color=rl.WHITE,
        roundness=0.12,
        segments=4,
        line_thickness=2,
      )

    # gear
    gear = self._get_gear_text()
    gx = bx + 305
    gy = by + 60

    self._draw_round_box(
      gx - 35, gy - 70, 70, 80,
      COLORS.GREEN_210,
      line_color=rl.WHITE,
      roundness=0.20,
      segments=8,
      line_thickness=3,
    )

    draw_text_ui_style(
      gear, gx, gy + 5, 70, rl.WHITE,
      font=self._font_display,
      border_width=2.0,
      shadow_offset=4.0,
      align="center_bottom",
    )

    # active carrot
    active_carrot = self._get_active_carrot()
    dx = bx + 200
    dy = by + 175

    if active_carrot >= 2:
      self._draw_round_box(
        dx - 55, dy - 38, 110, 48,
        rl.GREEN,
        line_color=rl.WHITE,
        roundness=0.25,
        segments=8,
        line_thickness=2,
      )
      draw_text_ui_style(
        "APN", dx, dy, 40, rl.WHITE,
        font=self._font_display,
        border_width=2.0,
        shadow_offset=4.0,
        align="center_bottom",
      )
    elif active_carrot >= 1:
      self._draw_round_box(
        dx - 55, dy - 38, 110, 48,
        COLORS.BLUE_210,
        line_color=rl.WHITE,
        roundness=0.25,
        segments=8,
        line_thickness=2,
      )
      draw_text_ui_style(
        "APM", dx, dy, 40, rl.WHITE,
        font=self._font_display,
        border_width=2.0,
        shadow_offset=4.0,
        align="center_bottom",
      )

    if self._get_nav_path_vertex_count() > 1:
      draw_text_ui_style(
        "ROUTE", dx, dy - 45, 30, rl.WHITE,
        font=self._font_display,
        border_width=2.0,
        shadow_offset=4.0,
        align="center_bottom",
      )

  def _draw_carrot_speed_limit_box(self, bx: int, by: int, speed_limit_info: tuple[int, int, int]):
    x_spd_limit, x_sign_type, road_limit_speed = speed_limit_info

    dx = bx + 75
    dy = by + 175

    disp_speed = 0
    limit_color = COLORS.GREEN_210
    label = "LIMIT"

    if x_spd_limit > 0 and x_sign_type != 22:
      disp_speed = int(x_spd_limit if ui_state.is_metric else (x_spd_limit * KM_TO_MILE + 0.5))
      label = "CAM"
      if self._blink_timer <= 8:
        limit_color = COLORS.RED_210
      else:
        limit_color = COLORS.YELLOW_210
    else:
      disp_speed = int(road_limit_speed if ui_state.is_metric else (road_limit_speed * KM_TO_MILE + 0.5))
      if self.speed > disp_speed + 2:
        limit_color = COLORS.RED_210
      else:
        limit_color = COLORS.WHITE_210

    draw_text_ui_style(
      label, dx, dy - 45, 30, rl.WHITE,
      font=self._font_display,
      border_width=2.0,
      shadow_offset=4.0,
      align="center_bottom",
    )

    self._draw_round_box(
      dx - 55, dy - 38, 110, 48,
      limit_color,
      line_color=rl.WHITE,
      roundness=0.25,
      segments=8,
      line_thickness=2,
    )

    draw_text_ui_style(
      str(disp_speed), dx, dy, 40, rl.WHITE,
      font=self._font_display,
      border_width=2.0,
      shadow_offset=4.0,
      align="center_bottom",
    )

  def _draw_carrot_main_background(self, bx: int, by: int, speed_limit_info: tuple[int, int, int]):
    x_spd_limit, x_sign_type, _ = speed_limit_info
    cam_detected = x_spd_limit > 0 and x_sign_type not in (22, 4)

    stroke_color = rl.WHITE
    if cam_detected and self._blink_timer > 8:
      bg_color = COLORS.RED_180
    else:
      bg_color = COLORS.BLACK_90

    if self._show_device_state > 0:
      self._draw_round_box(
        bx - 120, by - 270, 475, 495,
        bg_color,
        line_color=stroke_color,
        roundness=30.0 / 495.0,
        segments=12,
        line_thickness=2,
      )
    else:
      self._draw_round_box(
        bx - 120, by - 130, 475, 355,
        bg_color,
        line_color=stroke_color,
        roundness=30.0 / 355.0,
        segments=12,
        line_thickness=2,
      )

  def _draw_carrot_device_state(self, bx: int, by: int):
    if self._show_device_state <= 0:
      return

    dx = bx - 35
    dy = by - 200
    ok_color = COLORS.GREEN_190

    # CPU
    cpu_fill = COLORS.RED_SOLID if (self._cpu_temp > 80 and self._blink_timer <= 8) else ok_color
    self._draw_round_box(dx - 65, dy - 38, 130, 90, cpu_fill, line_color=rl.WHITE, roundness=0.16, segments=8, line_thickness=2)
    draw_text_ui_style("CPU", dx, dy - 5, 25, rl.WHITE, font=self._font_display, border_width=1.0, shadow_offset=4.0, align="center_bottom")
    draw_text_ui_style(self._cpu_temp_text, dx, dy + 40, 40, rl.WHITE, font=self._font_display, border_width=1.0, shadow_offset=4.0, align="center_bottom")

    # MEM
    dx2 = dx + 150
    mem_fill = COLORS.RED_SOLID if (self._memory_usage > 85 and self._blink_timer <= 8) else ok_color
    self._draw_round_box(dx2 - 65, dy - 38, 130, 90, mem_fill, line_color=rl.WHITE, roundness=0.16, segments=8, line_thickness=2)
    draw_text_ui_style("MEM", dx2, dy - 5, 25, rl.WHITE, font=self._font_display, border_width=1.0, shadow_offset=4.0, align="center_bottom")
    draw_text_ui_style(self._memory_usage_text, dx2, dy + 40, 40, rl.WHITE, font=self._font_display, border_width=1.0, shadow_offset=4.0, align="center_bottom")

    # DISK / VOLT
    dx3 = dx2 + 150
    self._draw_round_box(dx3 - 65, dy - 38, 130, 90, ok_color, line_color=rl.WHITE, roundness=0.16, segments=8, line_thickness=2)

    if self._disp_timer < 32:
      draw_text_ui_style("DISK", dx3, dy - 5, 25, rl.WHITE, font=self._font_display, border_width=1.0, shadow_offset=4.0, align="center_bottom")
      draw_text_ui_style(self._disk_usage_text, dx3, dy + 40, 40, rl.WHITE, font=self._font_display, border_width=1.0, shadow_offset=4.0, align="center_bottom")
    else:
      draw_text_ui_style("VOLT", dx3, dy - 5, 25, rl.WHITE, font=self._font_display, border_width=1.0, shadow_offset=4.0, align="center_bottom")
      draw_text_ui_style(self._voltage_text, dx3, dy + 40, 40, rl.WHITE, font=self._font_display, border_width=1.0, shadow_offset=4.0, align="center_bottom")

  def _draw_date_time(self, rect: rl.Rectangle) -> None:
    show_datetime = self._show_date_time
    if show_datetime <= 0:
      return

    self._refresh_date_time_text(time.localtime())

    x = int(rect.x + 170)
    y = int(rect.y + 120)

    if show_datetime in (1, 2):
      draw_text_ui_style(
        self._date_time_text, x, y, 100, rl.WHITE,
        font=self._font_display,
        border_width=3.0,
        shadow_offset=8.0,
        align="center_bottom",
      )

    if show_datetime in (1, 3):
      draw_text_ui_style(
        self._date_text, x, y + 70, 60, rl.WHITE,
        font=self._font_display,
        border_width=3.0,
        shadow_offset=8.0,
        align="center_bottom",
      )

  def _refresh_date_time_text(self, now: time.struct_time) -> None:
    minute_key = (now.tm_year, now.tm_yday, now.tm_hour, now.tm_min, now.tm_isdst)
    if minute_key == self._date_time_minute_key:
      return

    weekday = WEEKDAYS_KO[(now.tm_wday + 1) % 7]
    self._date_time_text = time.strftime("%H:%M", now)
    self._pv5_clock_text = format_pv5_clock(now)
    self._date_text = f"{time.strftime('%m-%d', now)}({weekday})"
    self._date_time_minute_key = minute_key

  def _get_tpms_color(self, tpms: float) -> rl.Color:
    if tpms < 5 or tpms > 60:
      return COLORS.WHITE_220
    if tpms < 31:
      return COLORS.TPMS_LOW
    return COLORS.WHITE_220

  def _get_tpms_text(self, tpms: float) -> str:
    if tpms < 5 or tpms > 60:
      return '  -'
    return f'{round(tpms):.0f}'

  def _draw_tpms(self, rect: rl.Rectangle) -> None:
    if self._show_tpms not in (1, 2, 3):
      return

    try:
      tpms = ui_state.sm['carState'].tpms
      fl = float(tpms.fl)
      fr = float(tpms.fr)
      rl_v = float(tpms.rl)
      rr = float(tpms.rr)
    except Exception:
      return

    bx = rect.x + rect.width - 125
    dw = 80

    if self._show_tpms in (1, 3):
      self._draw_tpms_values(bx, rect.y + 130, dw, fl, fr, rl_v, rr)
    if self._show_tpms in (2, 3):
      self._draw_tpms_values(bx, rect.y + rect.height - 125, dw, fl, fr, rl_v, rr)

  def _draw_tpms_values(
    self, bx: float, by: float, dw: float,
    fl: float, fr: float, rl_v: float, rr: float,
  ) -> None:
    draw_text_ui_style(
      self._get_tpms_text(fl), bx - dw, by - 55, 40, self._get_tpms_color(fl),
      font=self._font_display, border_width=1.0, shadow_offset=4.0, align='center_bottom',
    )
    draw_text_ui_style(
      self._get_tpms_text(fr), bx + dw, by - 55, 40, self._get_tpms_color(fr),
      font=self._font_display, border_width=1.0, shadow_offset=4.0, align='center_bottom',
    )
    draw_text_ui_style(
      self._get_tpms_text(rl_v), bx - dw, by + 70, 40, self._get_tpms_color(rl_v),
      font=self._font_display, border_width=1.0, shadow_offset=4.0, align='center_bottom',
    )
    draw_text_ui_style(
      self._get_tpms_text(rr), bx + dw, by + 70, 40, self._get_tpms_color(rr),
      font=self._font_display, border_width=1.0, shadow_offset=4.0, align='center_bottom',
    )

  def _get_turn_info_hud_data(self) -> dict:
    try:
      cm = ui_state.sm["carrotMan"]
    except Exception:
      return {
        "active_carrot": 0,
        "x_turn_info": 0,
        "x_dist_to_turn": 0,
        "n_go_pos_dist": 0,
        "n_go_pos_time": 0,
        "atc_type": "",
        "sdi_descr": "",
        "road_name": "",
        "tbt_main_text": "",
      }

    try:
      active_carrot = int(cm.activeCarrot)
    except Exception:
      active_carrot = 0

    try:
      x_turn_info = int(cm.xTurnInfo)
    except Exception:
      x_turn_info = 0

    try:
      x_dist_to_turn = int(cm.xDistToTurn)
    except Exception:
      x_dist_to_turn = 0

    try:
      n_go_pos_dist = int(cm.nGoPosDist)
    except Exception:
      n_go_pos_dist = 0

    try:
      n_go_pos_time = int(cm.nGoPosTime)
    except Exception:
      n_go_pos_time = 0

    try:
      atc_type = str(cm.atcType or "")
    except Exception:
      atc_type = ""

    try:
      sdi_descr = str(cm.szSdiDescr or "")
    except Exception:
      sdi_descr = ""

    try:
      road_name = str(cm.szPosRoadName or "")
    except Exception:
      road_name = ""

    try:
      tbt_main_text = str(cm.szTBTMainText or "")
    except Exception:
      tbt_main_text = ""

    return {
      "active_carrot": active_carrot,
      "x_turn_info": x_turn_info,
      "x_dist_to_turn": x_dist_to_turn,
      "n_go_pos_dist": n_go_pos_dist,
      "n_go_pos_time": n_go_pos_time,
      "atc_type": atc_type,
      "sdi_descr": sdi_descr,
      "road_name": road_name,
      "tbt_main_text": tbt_main_text,
    }

  def _format_turn_distance_text(self, dist_m: int) -> str:
    if dist_m <= 0:
      return ""

    if ui_state.is_metric:
      if dist_m < 1000:
        return f"{dist_m} m"
      return f"{dist_m / 1000.0:.1f} km"
    else:
      if dist_m < 1609:
        return f"{int(dist_m * 3.28084)} ft"
      return f"{dist_m / 1609.344:.1f} mi"

  def _format_eta_text(self, remain_sec: int) -> str:
    if remain_sec <= 0:
      return ""

    # Arrival time is wall-clock based; monotonic time cannot be converted to local time.
    eta_tm = time.localtime(time.time() + remain_sec)  # noqa: TID251
    remain_min = remain_sec / 60.0
    return f"도착: {remain_min:.1f}분({eta_tm.tm_hour:02d}:{eta_tm.tm_min:02d})"

  def _format_go_pos_distance_text(self, dist_m: int) -> str:
    if dist_m <= 0:
      return ""

    if ui_state.is_metric:
      return f"{dist_m / 1000.0:.1f}km"
    else:
      return f"{dist_m / 1000.0 * KM_TO_MILE:.1f}mile"

  def _draw_text_left_bottom(self, text: str, x: float, y: float, size: int, color, font=None, border_width: float = 2.0, shadow_offset: float = 4.0):
    if not text:
      return

    draw_text_ui_style(
      text, x, y, size, color,
      font=font or self._font_display,
      border_width=border_width,
      shadow_offset=shadow_offset,
      align="left_bottom",
    )

  def _draw_turn_icon(self, turn_info: int, bx: int, by: int, icon_size: int = 140):
    if turn_info == 1:
      self._draw_texture_rect(self._ic_turn_l, bx - icon_size / 2, by - icon_size / 2, icon_size, icon_size)
    elif turn_info == 2:
      self._draw_texture_rect(self._ic_turn_r, bx - icon_size / 2, by - icon_size / 2, icon_size, icon_size)
    elif turn_info == 3:
      self._draw_texture_rect(self._ic_lane_change_l, bx - icon_size / 2, by - icon_size / 2, icon_size, icon_size)
    elif turn_info == 4:
      self._draw_texture_rect(self._ic_lane_change_r, bx - icon_size / 2, by - icon_size / 2, icon_size, icon_size)
    elif turn_info == 7:
      self._draw_texture_rect(self._ic_turn_u, bx - icon_size / 2, by - icon_size / 2, icon_size, icon_size)
    elif turn_info == 6:
      draw_text_ui_style(
        "TG", bx, by + 20, 35, rl.WHITE,
        font=self._font_display,
        border_width=2.0,
        shadow_offset=4.0,
        align="center_bottom",
      )
    elif turn_info == 8:
      draw_text_ui_style(
        "목적지", bx, by + 20, 35, rl.WHITE,
        font=self._font_display,
        border_width=2.0,
        shadow_offset=4.0,
        align="center_bottom",
      )
    else:
      draw_text_ui_style(
        f"감속:{turn_info}", bx, by + 20, 35, rl.WHITE,
        font=self._font_display,
        border_width=2.0,
        shadow_offset=4.0,
        align="center_bottom",
      )

  def _draw_turn_info_hud(self, rect: rl.Rectangle):
    cp = ui_state.CP
    if rect.width < 1200 or (cp is not None and not cp.notCar and cp.carFingerprint == 'KIA_PV5'):
      return

    info = self._get_turn_info_hud_data()
    n_go_pos_dist = info["n_go_pos_dist"]
    n_go_pos_time = info["n_go_pos_time"]

    if not (n_go_pos_dist > 0 and n_go_pos_time > 0):
      return

    tbt_x = int(rect.x + rect.width - 800)
    tbt_y = int(rect.y + rect.height - 250)

    self._draw_round_box(
      tbt_x,
      tbt_y - 60,
      790,
      300,
      rl.Color(0, 0, 0, 120),
      line_color=rl.WHITE,
      roundness=30.0 / 300.0,
      segments=12,
      line_thickness=2,
    )

    if info["tbt_main_text"]:
      self._draw_text_left_bottom(
        info["tbt_main_text"], tbt_x + 20, tbt_y - 15, 40, rl.WHITE,
        font=self._font_bold, border_width=2.0, shadow_offset=4.0,
      )

    x_turn_info = info["x_turn_info"]
    x_dist_to_turn = info["x_dist_to_turn"]

    if x_turn_info > 0:
      bx = tbt_x + 100
      by = tbt_y + 85

      if info["atc_type"]:
        fill_color = rl.Color(0, 255, 0, 100) if "prepare" in info["atc_type"] else rl.GREEN
        self._draw_round_box(
          bx - 80, by - 90, 160, 230,
          fill_color,
          line_color=rl.BLACK,
          roundness=15.0 / 230.0,
          segments=8,
          line_thickness=1,
        )

      self._draw_turn_icon(x_turn_info, bx, by, 140)

      dist_text = self._format_turn_distance_text(x_dist_to_turn)
      if dist_text:
        draw_text_ui_style(
          dist_text,
          bx, by + 120, 40, rl.WHITE,
          font=self._font_bold,
          border_width=2.0,
          shadow_offset=4.0,
          align="center_bottom",
        )

    if info["sdi_descr"]:
      label_x = tbt_x + 200
      label_y = tbt_y + 200
      size = measure_text_cached(self._font_bold, info["sdi_descr"], 40)
      box_h = max(48, int(size.y + 13))
      self._draw_round_box(
        label_x - 10,
        label_y - int(size.y) - 2,
        int(size.x) + 20,
        box_h,
        rl.GREEN,
        roundness=10.0 / box_h,
        segments=8,
        line_thickness=0,
      )
      self._draw_text_left_bottom(
        info["sdi_descr"], label_x, label_y, 40, rl.WHITE,
        font=self._font_bold, border_width=1.5, shadow_offset=3.0,
      )
    elif info["road_name"]:
      self._draw_text_left_bottom(
        info["road_name"], tbt_x + 200, tbt_y + 200, 40, rl.WHITE,
        font=self._font_bold, border_width=1.5, shadow_offset=3.0,
      )

    eta_text = self._format_eta_text(n_go_pos_time)
    if eta_text:
      self._draw_text_left_bottom(
        eta_text, tbt_x + 190, tbt_y + 80, 50, rl.WHITE,
        font=self._font_bold, border_width=2.0, shadow_offset=4.0,
      )

    go_dist_text = self._format_go_pos_distance_text(n_go_pos_dist)
    if go_dist_text:
      self._draw_text_left_bottom(
        go_dist_text, tbt_x + 310, tbt_y + 130, 50, rl.WHITE,
        font=self._font_bold, border_width=2.0, shadow_offset=4.0,
      )

  def _draw_set_speed_carrot(self, rect: rl.Rectangle) -> None:

    # C drawHud anchor
    bx = int(rect.x + 140)
    by = int(rect.y + rect.height - 230)

    speed_limit_info = self._get_speed_limit_info()
    self._draw_carrot_main_background(bx, by, speed_limit_info)
    self._draw_carrot_traffic_light(bx, by)
    self._draw_carrot_speed_panel(bx, by)

    self._draw_carrot_lower_status(bx, by)
    self._draw_carrot_speed_limit_box(bx, by, speed_limit_info)
    self._draw_carrot_device_state(bx, by)

    self._draw_turn_info_hud(rect)



class PlotRenderer:
  PLOT_MAX = 400

  def __init__(self):
    self._plot_size = 0
    self._plot_index = 0
    self._plot_queue = [[0.0] * self.PLOT_MAX for _ in range(3)]
    self._plot_min = 0.0
    self._plot_max = 0.0
    self._plot_x = 350.0
    self._plot_width = 1000.0
    self._plot_y = 40.0
    self._plot_height = 300.0
    self._plot_dx = 2.0
    self._show_plot_mode_prev = -1
    self._ready = False
    self._title = ''

  def _clear(self):
    self._plot_size = 0
    self._plot_index = 0
    self._plot_min = 0.0
    self._plot_max = 0.0
    self._plot_queue = [[0.0] * self.PLOT_MAX for _ in range(3)]

  def _make_plot_data(self, sm, show_plot_mode: int):
    car_state = sm['carState']
    lp = sm['longitudinalPlan']
    car_control = sm['carControl']
    controls_state = sm['controlsState']

    a_ego = float(car_state.aEgo)
    v_ego = float(car_state.vEgo)

    accel = 0.0
    try:
      accel = float(lp.accels[0])
    except Exception:
      pass

    speeds_0 = 0.0
    try:
      speeds_0 = float(lp.speeds[0])
    except Exception:
      pass

    accel_out = 0.0
    try:
      accel_out = float(car_control.actuators.accel)
    except Exception:
      pass

    if show_plot_mode in (0, 1):
      return [a_ego, accel, accel_out], '1.Accel (Y:a_ego, G:a_target, O:a_out)'

    if show_plot_mode == 2:
      return [speeds_0, v_ego, a_ego], '2.Speed/Accel(Y:speed_0, G:v_ego, O:a_ego)'

    if show_plot_mode == 3:
      pos_32 = 0.0
      vel_32 = 0.0
      vel_0 = 0.0
      try:
        pos_32 = float(sm['modelV2'].position.x[32])
      except Exception:
        pass
      try:
        vel_32 = float(sm['modelV2'].velocity.x[32])
      except Exception:
        pass
      try:
        vel_0 = float(sm['modelV2'].velocity.x[0])
      except Exception:
        pass
      return [pos_32, vel_32, vel_0], '3.Model(Y:pos_32, G:vel_32, O:vel_0)'

    if show_plot_mode == 4:
      a_lead_k = 0.0
      v_rel = 0.0
      try:
        a_lead_k = float(sm['radarState'].leadOne.aLeadK)
      except Exception:
        pass
      try:
        v_rel = float(sm['radarState'].leadOne.vRel)
      except Exception:
        pass
      return [accel, a_lead_k, v_rel], '4.Lead(Y:accel, G:a_lead, O:v_rel)'

    if show_plot_mode == 5:
      a_lead = 0.0
      j_lead = 0.0
      try:
        a_lead = float(sm['radarState'].leadOne.aLead)
      except Exception:
        pass
      try:
        j_lead = float(sm['radarState'].leadOne.jLead)
      except Exception:
        pass
      return [a_ego, a_lead, j_lead], '5.Lead(Y:a_ego, G:a_lead, O:j_lead)'

    if show_plot_mode == 6:
      actual_lat_accel = 0.0
      desired_lat_accel = 0.0
      output = 0.0
      try:
        actual_lat_accel = float(controls_state.lateralControlState.torqueState.actualLateralAccel) * 10.0
      except Exception:
        pass
      try:
        desired_lat_accel = float(controls_state.lateralControlState.torqueState.desiredLateralAccel) * 10.0
      except Exception:
        pass
      try:
        output = float(controls_state.lateralControlState.torqueState.output) * 10.0
      except Exception:
        pass
      return [actual_lat_accel, desired_lat_accel, output], '6.Steer(Y:actual, G:desire, O:output)'

    if show_plot_mode == 7:
      actual_angle = float(car_state.steeringAngleDeg)
      target_angle = 0.0
      angle_offset = 0.0
      try:
        target_angle = float(car_control.actuators.steeringAngleDeg)
      except Exception:
        pass
      try:
        angle_offset = float(sm['liveParameters'].angleOffsetDeg) * 10.0
      except Exception:
        pass
      return [actual_angle, target_angle, angle_offset], '7.SteerA (Y:Actual, G:Target, O:Offset*10)'

    if show_plot_mode == 8:
      curvature = 0.0
      try:
        curvature = float(car_control.actuators.curvature) * 10000.0
      except Exception:
        pass
      return [curvature, curvature, curvature], '8.Curvature (*10000)'

    return [0.0, 0.0, 0.0], 'no data'

  def _update_plot_queue(self, plot_data):
    self._plot_index = (self._plot_index + 1) % self.PLOT_MAX

    for i in range(3):
      self._plot_queue[i][self._plot_index] = float(plot_data[i])

    if self._plot_size < self.PLOT_MAX:
      self._plot_size += 1

    self._plot_min = float('inf')
    self._plot_max = float('-inf')
    for i in range(3):
      values = self._plot_queue[i][:self._plot_size] if self._plot_size < self.PLOT_MAX else self._plot_queue[i]
      self._plot_min = min(self._plot_min, min(values))
      self._plot_max = max(self._plot_max, max(values))

    if self._plot_min == float('inf'):
      self._plot_min = -2.0
    if self._plot_max == float('-inf'):
      self._plot_max = 2.0

    if self._plot_min > -2.0:
      self._plot_min = -2.0
    if self._plot_max < 2.0:
      self._plot_max = 2.0

  def _draw_plotting(self, index: int, x_base: float, y_base: float, color, font):
    if self._plot_size <= 0:
      return

    plot_range = self._plot_max - self._plot_min
    plot_ratio = self._plot_height if plot_range < 1.0 else (self._plot_height / plot_range)

    prev = None
    latest_x = None
    latest_y = None
    latest_value = 0.0

    for i in range(self._plot_size):
      data = self._plot_queue[index][(self._plot_index - i + self.PLOT_MAX) % self.PLOT_MAX]
      plot_y = y_base + self._plot_height - (data - self._plot_min) * plot_ratio
      plot_x = x_base + (self._plot_size - i) * self._plot_dx

      pt = rl.Vector2(plot_x, plot_y)
      if prev is not None:
        rl.draw_line_ex(prev, pt, 3.0, color)
      else:
        latest_x = plot_x
        latest_y = plot_y
        latest_value = data
      prev = pt

    if latest_x is not None and latest_y is not None:
      draw_text_ui_style(
        f'{latest_value:.2f}', latest_x + 50, latest_y + (40 if index > 0 else 0), 40, color,
        font=font, border_width=2.0, shadow_offset=4.0, align='center_bottom',
      )

  def draw(self, rect: rl.Rectangle, font, show_plot_mode: int) -> None:
    self.update(show_plot_mode)
    self.paint(rect, font)

  def update(self, show_plot_mode: int) -> None:
    self._ready = False
    if show_plot_mode == 0:
      return
    try:
      if not ui_state.sm.alive['carState'] or not ui_state.sm.alive['longitudinalPlan']:
        return
    except Exception:
      return

    if show_plot_mode != self._show_plot_mode_prev:
      self._clear()
      self._show_plot_mode_prev = show_plot_mode

    try:
      plot_data, title = self._make_plot_data(ui_state.sm, show_plot_mode)
    except Exception:
      return

    self._update_plot_queue(plot_data)
    self._title = title
    self._ready = True

  def paint(self, rect: rl.Rectangle, font) -> None:
    if not self._ready or rect.width < 1200:
      return

    x_base = rect.x + self._plot_x
    y_base = rect.y + self._plot_y
    colors = [rl.YELLOW, rl.GREEN, rl.Color(255, 165, 0, 255)]

    for i in range(3):
      self._draw_plotting(i, x_base, y_base, colors[i], font)

    draw_text_ui_style(
      self._title, x_base + 400, y_base - 20, 25, rl.WHITE,
      font=font, border_width=2.0, shadow_offset=4.0, align='center_bottom',
    )
