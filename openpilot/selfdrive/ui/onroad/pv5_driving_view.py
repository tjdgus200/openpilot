"""Onroad display selection and trip statistics for the PV5 comma 3/3X UI."""
import math
import time
from enum import IntEnum

import pyray as rl

from openpilot.common.constants import CV
from openpilot.selfdrive.ui.carrot_param_cache import TimedSnapshotCache
from openpilot.system.ui.lib.text_draw import draw_text_ui_style
from openpilot.system.ui.lib.text_measure import measure_text_cached
from tools.jetlink.hud_rate import PARAM as HUD_RATE_PARAM, RATES as HUD_RATES, selection as hud_rate_selection  # noqa: TID251


class DrivingView(IntEnum):
  CAMERA = 0
  ROAD = 1
  MAP = 2
  SPLIT = 3
  DUAL_CAMERA = 4
  INFO_BAR = 5
  SUMMARY = 6
  PARKED = 7


DISPLAY_VIEWS = (DrivingView.CAMERA, DrivingView.ROAD, DrivingView.MAP, DrivingView.SPLIT, DrivingView.DUAL_CAMERA, DrivingView.INFO_BAR)
DISPLAY_LABELS = ('카메라', 'HUD 도로', '네이버 지도', '카메라+레이더', '일반각+광각', '정보 바만')
LAYOUT_PARAM = 'Pv5CommaDrivingView'
CAR_STATE_AGE = .25
PV5_VOLTAGE_MAX_AGE_NS = 650_000_000
INK = rl.Color(244, 247, 248, 255)
MUTED = rl.Color(183, 196, 202, 255)
ACCENT = rl.Color(151, 226, 188, 255)
SUMMARY_BG = rl.Color(21, 33, 40, 255)
CARD_BG = rl.Color(28, 43, 51, 255)
SELECTOR_BG = rl.Color(20, 33, 41, 242)
SELECTOR_TEXT = rl.Color(17, 43, 34, 255)
DIVIDER = rl.Color(56, 74, 82, 255)
BAR_CLEAR = rl.Color(10, 16, 21, 0)
BAR_DARK = rl.Color(10, 16, 21, 245)
BAR_CLOCK_SIZE = 49
DRIVING_BAR_HEIGHT = 264
DRIVING_HEADER_HEIGHT = 96
DRIVING_HEADER_WIDTH = 1808
DRIVING_HEADER_BASE_WIDTH = 1518
DRIVING_HEADER_JETSON_OFFSET = 1190
DRIVING_BAR_BG = rl.Color(17, 25, 35, 255)
DRIVING_HEADER_BG = rl.Color(10, 17, 24, 200)
DRIVING_MODEL_BG = rl.Color(22, 40, 56, 255)
DRIVING_MODEL_BORDER = rl.Color(101, 154, 185, 255)
CONTROL_ACTIVE_BG = rl.Color(16, 76, 58, 255)
CONTROL_ACTIVE_BORDER = rl.Color(100, 193, 150, 255)
CONTROL_INACTIVE_BG = rl.Color(79, 51, 39, 255)
CONTROL_INACTIVE_BORDER = rl.Color(143, 97, 74, 255)
CONTROL_INACTIVE_INK = rl.Color(255, 220, 194, 255)
CONTROL_IDLE_BG = rl.Color(27, 34, 42, 255)
CONTROL_OFF_BG = rl.Color(42, 49, 56, 255)
CONTROL_PAUSED_BG = rl.Color(75, 55, 25, 255)
CONTROL_PAUSED_BORDER = rl.Color(191, 143, 64, 255)
CONTROL_PAUSED_INK = rl.Color(255, 205, 116, 255)
CONTROL_OEM_BG = rl.Color(29, 63, 86, 255)
CONTROL_OEM_INK = rl.Color(169, 217, 248, 255)
SET_SPEED_PULSE_BG = rl.Color(25, 57, 52, 255)
POSTED_LIMIT_RING = rl.Color(229, 77, 78, 255)
POSTED_LIMIT_INK = rl.Color(19, 26, 33, 255)
DEVICE_STATE_MAX_AGE = 1.5
HEALTH_UNKNOWN = rl.Color(155, 160, 165, 255)
HEALTH_NORMAL = rl.Color(255, 255, 255, 255)
HEALTH_CAUTION = rl.Color(255, 210, 80, 255)
HEALTH_DANGER = rl.Color(255, 80, 80, 255)
HEALTH_LABELS = ('CPU', 'MEM', '칩')
JETSON_STATUS = {
  'unknown': ('확인 불가', HEALTH_UNKNOWN),
  'waiting': ('연결 대기', MUTED),
  'connecting': ('연결 중', HEALTH_CAUTION),
  'loading': ('모델 준비', HEALTH_CAUTION),
  'updating': ('업데이트', HEALTH_CAUTION),
  'ready': ('연결됨', CONTROL_OEM_INK),
  'active': ('추론 중', ACCENT),
  'error': ('연결 오류', HEALTH_DANGER),
}
WHEEL_ANCHOR = .95
SELECTOR_SECONDS = 5.0


class ControlStatus(IntEnum):
  UNKNOWN = 0
  INACTIVE = 1
  COMMA = 2
  STOCK = 3
  DRIVER = 4
  PAUSED = 5


CONTROL_TILE_STYLE = {
  ControlStatus.UNKNOWN: (CONTROL_IDLE_BG, DIVIDER, MUTED, '상태 미확인'),
  ControlStatus.INACTIVE: (CONTROL_INACTIVE_BG, CONTROL_INACTIVE_BORDER, CONTROL_INACTIVE_INK, '운전자'),
  ControlStatus.PAUSED: (CONTROL_PAUSED_BG, CONTROL_PAUSED_BORDER, CONTROL_PAUSED_INK, '일시정지'),
  ControlStatus.COMMA: (CONTROL_ACTIVE_BG, CONTROL_ACTIVE_BORDER, ACCENT, ''),
  ControlStatus.STOCK: (CONTROL_OEM_BG, DIVIDER, CONTROL_OEM_INK, '순정 크루즈'),
  ControlStatus.DRIVER: (CONTROL_INACTIVE_BG, CONTROL_INACTIVE_BORDER, CONTROL_INACTIVE_INK, '운전자'),
}
CONTROL_PULSE_BG = {
  ControlStatus.INACTIVE: rl.Color(114, 68, 49, 255),
  ControlStatus.COMMA: rl.Color(24, 105, 79, 255),
  ControlStatus.STOCK: rl.Color(35, 84, 116, 255),
  ControlStatus.DRIVER: rl.Color(114, 68, 49, 255),
  ControlStatus.PAUSED: rl.Color(103, 74, 29, 255),
}
CONTROL_STEERING_OFF_STYLE = (CONTROL_OFF_BG, DIVIDER, INK, '꺼짐')
CONTROL_STEERING_OFF_PULSE_BG = rl.Color(64, 74, 84, 255)
LATERAL_INACTIVE_STATUS = {'off': ControlStatus.INACTIVE, 'paused': ControlStatus.PAUSED}


class CommaControlFeedback:
  def __init__(self):
    self._states = [None, None]
    self._started = [-math.inf, -math.inf]
    self._session = None
    self._last = -math.inf

  def update(self, statuses: tuple[ControlStatus, ControlStatus], session: int, now: float, visible: bool) -> tuple[bool, bool]:
    reseed = session != self._session or not 0.0 <= now - self._last <= CAR_STATE_AGE
    self._session, self._last = session, now
    for i, status in enumerate(statuses):
      previous = self._states[i]
      # Comma and OEM are separate control sources. Driver and inactive are
      # unassisted, so changing between unassisted labels does not blink.
      current = status if status in (ControlStatus.COMMA, ControlStatus.STOCK) else ControlStatus.INACTIVE
      if not visible or status == ControlStatus.UNKNOWN:
        current = None
      self._states[i] = current
      if reseed or current is None or previous is None:
        self._started[i] = -math.inf
      elif current != previous:
        self._started[i] = now
    return self._pulsing(0, now), self._pulsing(1, now)

  def _pulsing(self, index: int, now: float) -> bool:
    elapsed = now - self._started[index]
    return elapsed < .18 or .30 <= elapsed < .48


def _read_selection(params) -> DrivingView:
  # The typed getter handles malformed INT values without native conversion errors.
  value = params.get(LAYOUT_PARAM)
  return DrivingView(value) if value in DISPLAY_VIEWS else DrivingView.CAMERA


def fresh_sample(sm, name: str, started_frame: int, now: float, max_age: float):
  if (sm.seen[name] and sm.valid[name] and sm.alive[name] and sm.recv_frame[name] >= started_frame
      and 0.0 <= now - sm.recv_time[name] <= max_age
      and 0.0 <= now - sm.logMonoTime[name] * 1e-9 <= max_age):
    return sm[name]
  return None


def format_pv5_clock(now: time.struct_time) -> str:
  return f"{now.tm_hour % 12 or 12}:{now.tm_min:02d} {'AM' if now.tm_hour < 12 else 'PM'}"


def comma_control_status(car_state, car_control, selfdrive_state, cp, now: float) -> tuple[ControlStatus, ControlStatus]:
  if car_state is None or car_control is None or not car_state.canValid or car_state.canTimeout:
    return ControlStatus.UNKNOWN, ControlStatus.UNKNOWN
  # Legacy active packets still carry positive evidence via latActive.
  lateral = ControlStatus.COMMA if car_control.latActive else LATERAL_INACTIVE_STATUS.get(
    str(getattr(car_control, 'pv5LateralState', 'unknown')), ControlStatus.UNKNOWN,
  )
  # ACC_REQ on the openpilot-longitudinal path is not the stock SCC mode.
  if getattr(cp, 'openpilotLongitudinalControl', False):
    if selfdrive_state is None:
      return lateral, ControlStatus.UNKNOWN
    if (not selfdrive_state.enabled or not car_control.enabled or selfdrive_state.parkedDashcamBlocking or
        getattr(cp, 'passive', False) or car_state.gearShifter != 'drive' or car_state.parkingBrake or car_state.brakeHoldActive):
      return lateral, ControlStatus.INACTIVE
    if not selfdrive_state.active:
      # Re-arming at a stop can explicitly wait for the driver's brake release.
      pre_enabled = selfdrive_state.state == 'preEnabled' and car_state.standstill and car_state.brakePressed
      return lateral, ControlStatus.PAUSED if pre_enabled else ControlStatus.INACTIVE
    # Pedal input can arrive before the longitudinal override event.
    if car_control.cruiseControl.override or (car_control.longActive and (car_state.gasPressed or car_state.brakePressed)):
      return lateral, ControlStatus.PAUSED
    return lateral, ControlStatus.COMMA if car_control.longActive else ControlStatus.INACTIVE
  stamp = car_state.pv5OemCruiseMonoTime
  if stamp > 0 and 0 <= now - stamp * 1e-9 <= CAR_STATE_AGE:
    return lateral, ControlStatus.STOCK if car_state.cruiseState.enabled else ControlStatus.DRIVER
  return lateral, ControlStatus.UNKNOWN


def _health_field(value, unit, caution):
  if value is None:
    return '--', HEALTH_UNKNOWN
  color = HEALTH_DANGER if value >= 90 else HEALTH_CAUTION if value >= caution else HEALTH_NORMAL
  return f'{value:.0f}{unit}', color


UNKNOWN_HEALTH = (('--', HEALTH_UNKNOWN),) * len(HEALTH_LABELS)


class CommaHealth:
  def __init__(self):
    self._frame = None
    self._fields = UNKNOWN_HEALTH

  def sample(self, sm, now: float):
    name = 'deviceState'
    device = fresh_sample(sm, name, -1, now, DEVICE_STATE_MAX_AGE)
    if device is None:
      self._frame = None
      return UNKNOWN_HEALTH
    frame = sm.recv_frame[name]
    if frame != self._frame:
      cpu = [value for value in device.cpuUsagePercent if 0 <= value <= 100]
      memory = device.memoryUsagePercent
      temperatures = (value for value in device.cpuTempC if -50 <= value <= 200)
      self._fields = (
        _health_field(sum(cpu) / len(cpu) if cpu else None, '%', 80),
        _health_field(memory if 0 <= memory <= 100 else None, '%', 80),
        _health_field(max(temperatures, default=None), '°C', 75),
      )
      self._frame = frame
    return self._fields


class TripSummary:
  def __init__(self):
    self._started_frame = -1
    self._last_distance = None
    self._distance_m = 0.0

  def update(self, started_frame: int, started_time: float, now: float, sm) -> tuple[float | None, int, float | None]:
    if self._started_frame != started_frame:
      self._started_frame = started_frame
      self._last_distance = None
      self._distance_m = 0.0

    elapsed = max(0.0, now - started_time)
    state = fresh_sample(sm, 'selfdriveState', started_frame, now, .5)
    if state is None:
      return None, int(elapsed), None
    distance = float(state.distanceTraveled)
    if not math.isfinite(distance) or distance < 0:
      return None, int(elapsed), None

    if self._last_distance is None:
      self._distance_m = distance
    else:
      # A fresh selfdrived restart starts a new monotone counter at zero.
      self._distance_m += distance - self._last_distance if distance >= self._last_distance else distance
    self._last_distance = distance
    average = self._distance_m / elapsed if elapsed >= 1.0 else None
    return self._distance_m, int(elapsed), average


def layout_scale(rect):
  return min(rect.width / 2100, rect.height / 1020)


def layout_label(text, x, y, size, font, color=INK, align='center'):
  draw_text_ui_style(text, x, y, size, color, font=font, border_width=0, shadow_offset=0,
                     align=align, y_offset=0)


def bottom_bar_y(rect):
  return rect.y + rect.height - 89 * layout_scale(rect)


def driving_bar_height(rect):
  return DRIVING_BAR_HEIGHT * layout_scale(rect)


def vehicle_voltage_text(car_state, now_ns: int) -> str:
  stamp = getattr(car_state, "pv5VehicleVoltageMonoTime", 0)
  millivolts = getattr(car_state, "pv5VehicleVoltageMv", 0)
  if 0 < stamp and 0 <= now_ns - stamp < PV5_VOLTAGE_MAX_AGE_NS and 0 < millivolts < 0xFFFF:
    return f"{millivolts / 1000:.1f} V"
  return "--"


def nav_badge_rect(rect):
  clock = Pv5DrivingLayout._clock_rect(rect)
  scale = layout_scale(rect)
  return rl.Rectangle(clock.x + DRIVING_HEADER_BASE_WIDTH * scale, clock.y,
                      (DRIVING_HEADER_WIDTH - DRIVING_HEADER_BASE_WIDTH) * scale, clock.height)


def _header_label_size(font, text: str, size: float, max_width: float) -> float:
  width = measure_text_cached(font, text, size).x
  return size * max_width / width if width > max_width else size


def render_driving_header(rect, font, clock: str, health, jetson_status: str, menu_available: bool,
                          nav_input_labels: tuple[str, str] | None = None, *, vehicle_voltage: str = "--",
                          model_label: str | None = None):
  scale = layout_scale(rect)
  clock_box = Pv5DrivingLayout._clock_rect(rect)
  y = clock_box.y + clock_box.height / 2
  width = DRIVING_HEADER_WIDTH if nav_input_labels is not None else DRIVING_HEADER_BASE_WIDTH
  rl.draw_rectangle_rounded(rl.Rectangle(clock_box.x, clock_box.y, width * scale, clock_box.height), .42, 6, DRIVING_HEADER_BG)
  layout_label(clock, clock_box.x + 20 * scale, y, 43 * scale, font, align='left_center')
  if menu_available:
    arrow_x = clock_box.x + clock_box.width - 19 * scale
    lower = rl.Vector2(arrow_x, y + 4 * scale)
    rl.draw_line_ex(rl.Vector2(arrow_x - 7 * scale, y - 4 * scale), lower, 2 * scale, MUTED)
    rl.draw_line_ex(lower, rl.Vector2(arrow_x + 7 * scale, y - 4 * scale), 2 * scale, MUTED)
  for (offset, value_offset), label, (value, color) in zip(((292, 137), (551, 145), (830, 91)), HEALTH_LABELS, health, strict=True):
    x = clock_box.x + offset * scale
    rl.draw_rectangle_rec(rl.Rectangle(x, y - 14 * scale, 2 * scale, 28 * scale), DIVIDER)
    layout_label(label, x + 24 * scale, y, 37 * scale, font, MUTED, 'left_center')
    layout_label(value, x + value_offset * scale, y, 37 * scale, font, color, 'left_center')

  x = clock_box.x + 1120 * scale
  layout_label(vehicle_voltage, x, y, 35 * scale, font,
               HEALTH_UNKNOWN if vehicle_voltage == "--" else INK)

  x = clock_box.x + DRIVING_HEADER_JETSON_OFFSET * scale
  text, color = JETSON_STATUS[jetson_status]
  rl.draw_rectangle_rec(rl.Rectangle(x, y - 14 * scale, 2 * scale, 28 * scale), DIVIDER)
  if model_label:
    # Keep Jetson and the running model side by side in the existing header.
    jetson_width = 116 * scale
    jetson_center = x + jetson_width / 2
    layout_label('젯슨', jetson_center, y - 13 * scale, 22 * scale, font, MUTED)
    status_size = _header_label_size(font, text, 23 * scale, jetson_width - 12 * scale)
    layout_label(text, jetson_center, y + 13 * scale, status_size, font, color)
    model_x = x + jetson_width
    model_width = clock_box.x + (DRIVING_HEADER_BASE_WIDTH - 6) * scale - model_x
    model_box = rl.Rectangle(model_x, y - 28 * scale, model_width, 56 * scale)
    rl.draw_rectangle_rounded(model_box, .30, 6, DRIVING_MODEL_BG)
    rl.draw_rectangle_rounded_lines_ex(model_box, .30, 6, 2 * scale, DRIVING_MODEL_BORDER)
    model_center = model_x + model_width / 2
    layout_label('추론 모델', model_center, y - 17 * scale, 15 * scale, font, DRIVING_MODEL_BORDER)
    name_size = _header_label_size(font, model_label, 26 * scale, model_width - 20 * scale)
    layout_label(model_label, model_center, y + 10 * scale, name_size, font)
  else:
    layout_label('젯슨', x + 24 * scale, y, 37 * scale, font, MUTED, 'left_center')
    layout_label(text, x + 128 * scale, y, 37 * scale, font, color, 'left_center')
  if nav_input_labels is not None:
    x = clock_box.x + DRIVING_HEADER_BASE_WIDTH * scale
    rl.draw_rectangle_rec(rl.Rectangle(x, y - 22 * scale, 2 * scale, 44 * scale), DIVIDER)
    layout_label(f'NOO {nav_input_labels[0]}', x + 18 * scale, y - 14 * scale, 23 * scale, font, INK, 'left_center')
    layout_label(nav_input_labels[1], x + 18 * scale, y + 14 * scale, 24 * scale, font, MUTED, 'left_center')


def _render_control_tile(rect, title: str, status: ControlStatus, scale: float, font, pulse: bool, *, steering: bool):
  steering_off = steering and status == ControlStatus.INACTIVE
  background, border, color, label = CONTROL_STEERING_OFF_STYLE if steering_off else CONTROL_TILE_STYLE[status]
  if pulse and status != ControlStatus.UNKNOWN:
    background, border = CONTROL_STEERING_OFF_PULSE_BG if steering_off else CONTROL_PULSE_BG[status], color
  rl.draw_rectangle_rounded(rect, .26, 8, background)
  border_width = 2 if status == ControlStatus.UNKNOWN else 4
  rl.draw_rectangle_rounded_lines_ex(rect, .26, 8, border_width * scale, border)
  x = rect.x + rect.width / 2
  layout_label(title, x, rect.y + 45 * scale, 46 * scale, font, MUTED)
  layout_label(label or ('켜짐' if steering else '콤마 제어'), x, rect.y + 126 * scale, 72 * scale, font, color)


def render_bottom_bar(rect, font, speed: str, unit: str, set_speed: str, control_status: tuple[ControlStatus, ControlStatus], *,
                      posted_limit: int | None = None,
                      control_pulse: tuple[bool, bool] = (False, False),
                      set_speed_scale: float = 1.0, set_speed_direction: int = 0):
  scale = layout_scale(rect)
  height = driving_bar_height(rect)
  top = rect.y + rect.height - height
  rl.draw_rectangle_rec(rl.Rectangle(rect.x, top, rect.width, height), DRIVING_BAR_BG)
  rl.draw_rectangle_rec(rl.Rectangle(rect.x, top, rect.width, 2 * scale), DIVIDER)
  for fraction in (.197, .282, .79):
    rl.draw_rectangle_rec(rl.Rectangle(rect.x + fraction * rect.width, top + 53 * scale, 2 * scale, 158 * scale), DIVIDER)

  speed_x = rect.x + .032 * rect.width
  layout_label('실제 속도', speed_x, top + 65 * scale, 43 * scale, font, MUTED, 'left_center')
  layout_label(speed, speed_x, top + 172 * scale, (105 if len(speed) > 2 else 142) * scale, font, align='left_center')
  # Reserve room for a three-digit actual speed and a metric or imperial unit.
  unit_x = rect.x + .1715 * rect.width
  layout_label(unit, unit_x, top + 205 * scale, 30 * scale, font, MUTED)

  limit_x = rect.x + .24 * rect.width
  limit_y = top + 175 * scale
  layout_label('제한속도', limit_x, top + 65 * scale, 36 * scale, font, MUTED)
  if posted_limit is None:
    layout_label('--', limit_x, limit_y, 61 * scale, font, MUTED)
  else:
    center = rl.Vector2(limit_x, limit_y)
    rl.draw_circle_v(center, 65 * scale, POSTED_LIMIT_RING)
    rl.draw_circle_v(center, 57 * scale, INK)
    limit_size = 45 if posted_limit >= 100 else 61
    layout_label(str(posted_limit), limit_x, limit_y, limit_size * scale, font, POSTED_LIMIT_INK)

  for i, (fraction, title, status, pulse) in enumerate(zip((.295, .542), ('조향', '가감속'), control_status, control_pulse, strict=True)):
    tile = rl.Rectangle(rect.x + fraction * rect.width, top + 26 * scale, .235 * rect.width, height - 52 * scale)
    _render_control_tile(tile, title, status, scale, font, pulse, steering=i == 0)

  set_x = rect.x + .886 * rect.width
  if set_speed != '--' and set_speed_scale > 1.02:
    box = rl.Rectangle(rect.x + .802 * rect.width, top + 26 * scale, .182 * rect.width, height - 52 * scale)
    rl.draw_rectangle_rounded(box, .26, 8, SET_SPEED_PULSE_BG)
  layout_label('설정 속도', set_x, top + 77 * scale, 43 * scale, font, MUTED)
  value_y = top + 175 * scale
  layout_label(set_speed, set_x, value_y, 98 * scale * set_speed_scale, font, MUTED if set_speed == '--' else ACCENT)
  if set_speed_direction:
    # Clear all three digits at the maximum pulse size and font scale.
    arrow_x = set_x + 164 * scale
    tip = rl.Vector2(arrow_x, value_y - set_speed_direction * 10 * scale)
    base_y = value_y + set_speed_direction * 6 * scale
    rl.draw_line_ex(rl.Vector2(arrow_x - 13 * scale, base_y), tip, 4 * scale, ACCENT)
    rl.draw_line_ex(tip, rl.Vector2(arrow_x + 13 * scale, base_y), 4 * scale, ACCENT)


def render_parked_bar(rect, font, clock: str, speed: str, unit: str, set_speed: str, steer: float | None):
  scale = layout_scale(rect)
  y = bottom_bar_y(rect)
  height = int(180 * scale)
  rl.draw_rectangle_gradient_v(int(rect.x), int(rect.y + rect.height - height),
                               int(rect.width), height, BAR_CLEAR, BAR_DARK)
  size = BAR_CLOCK_SIZE * scale
  layout_label(clock, rect.x + .51 * rect.width, y - 12 * scale, size, font)
  x = rect.x + .668 * rect.width
  layout_label(speed, x, y, 80 * scale, font, align='right_center')
  layout_label(unit, x + 16 * scale, y + 10 * scale, 30 * scale, font, MUTED, 'left_center')
  x = rect.x + .775 * rect.width
  layout_label('SET', x, y, 29 * scale, font, MUTED, 'right_center')
  layout_label(set_speed, x + 19 * scale, y, 54 * scale, font, align='left_center')
  if steer is not None:
    layout_label(f'{steer:+.0%}', rect.x + rect.width - 150 * scale, y, 33 * scale, font, MUTED, 'right_center')


class Pv5DrivingLayout:
  def __init__(self, params):
    self._params = params
    self._selection = TimedSnapshotCache(DrivingView.CAMERA, lambda: _read_selection(params))
    self._hud_fps = TimedSnapshotCache(HUD_RATES[0], lambda: HUD_RATES[hud_rate_selection(params.get(HUD_RATE_PARAM))])
    self._trip = TripSummary()
    self._started_frame = -1
    self._pressed_view = None
    self._pressed_clock = False
    self._selector_deadline = None
    self.parked = False
    self.charge_parked = False
    self.stats = (None, 0, None)
    self.park_summary_priority = False
    self.model_nav_labels = None

  @property
  def selected(self) -> DrivingView:
    return self._selection.value

  @property
  def info_bar_only(self) -> bool:
    return self.selected == DrivingView.INFO_BAR and not self.charge_parked

  @property
  def selector_pinned(self) -> bool:
    return self.parked and not self.info_bar_only

  def road_target_fps(self, now: float) -> int:
    return self._hud_fps.refresh(now)

  def update(self, state, now: float) -> DrivingView:
    frame = state.started_frame
    if frame != self._started_frame:
      self._started_frame = frame
      self.close_selector()
    self._selection.refresh(now)
    self.stats = self._trip.update(frame, state.started_time, now, state.sm)
    car_state = fresh_sample(state.sm, 'carState', frame, now, CAR_STATE_AGE)
    self.park_summary_priority = False
    self.charge_parked = getattr(state, 'charge_dashcam_active', False)
    self.parked = getattr(state, 'parked_dashcam_active', False) or self.charge_parked
    if self.parked:
      if self.selector_pinned and self._selector_deadline is not None:
        self.close_selector()
      return DrivingView.PARKED
    if self.info_bar_only:
      return DrivingView.INFO_BAR
    if (car_state is not None and car_state.gearShifter == 'park' and car_state.canValid and not car_state.canTimeout
        and math.isfinite(car_state.vEgoRaw) and math.isfinite(car_state.vEgo)):
      # Follow the same Park transition that controls inference and brightness.
      selfdrive = fresh_sample(state.sm, 'selfdriveState', frame, now, CAR_STATE_AGE)
      self.park_summary_priority = selfdrive is not None and selfdrive.parkedDashcamBlocking
      return DrivingView.SUMMARY
    return self.selected

  @staticmethod
  def _button_rect(rect, view: DrivingView, parked: bool = False):
    scale = layout_scale(rect)
    y = bottom_bar_y(rect) - 128 * scale if parked else rect.y + rect.height - driving_bar_height(rect) - 82 * scale
    return rl.Rectangle(rect.x + (.205 + .121 * view) * rect.width,
                        y, .106 * rect.width, 66 * scale)

  @staticmethod
  def _clock_rect(rect):
    scale = layout_scale(rect)
    return rl.Rectangle(rect.x + 39 * scale, rect.y + 21 * scale, 278 * scale, 64 * scale)

  def driver_position(self, rect, width: float, height: float) -> tuple:
    if self.parked:
      x = rect.x + 22
      leftmost = self._button_rect(rect, DISPLAY_VIEWS[0], parked=True)
      if x + width > leftmost.x - 10:
        # The native preview keeps its size when it fits to the left of the selector.
        factor = max(0., (leftmost.x - x - 10) / width)
        width, height = width * factor, height * factor
      return x, rect.y + rect.height - height + 2, width, height
    scale = layout_scale(rect)
    width = min(width, 150 * scale)
    height = min(height, 112 * scale)
    return (rect.x + WHEEL_ANCHOR * rect.width - width - 45 * scale,
            rect.y + 12 * scale, width, height)

  def cancel_press(self):
    self._pressed_view = None
    self._pressed_clock = False

  def close_selector(self):
    self._selector_deadline = None
    self.cancel_press()

  def menu_open(self, now: float) -> bool:
    if self._selector_deadline is not None and now >= self._selector_deadline:
      self.close_selector()
    return self._selector_deadline is not None

  def press(self, rect, point, now: float) -> bool:
    open_menu = self.menu_open(now)
    if not self.selector_pinned and rl.check_collision_point_rec(point, self._clock_rect(rect)):
      self._pressed_clock = True
      return True
    if self.selector_pinned or open_menu:
      for view in DISPLAY_VIEWS:
        if rl.check_collision_point_rec(point, self._button_rect(rect, view, self.parked)):
          self._pressed_view = view
          return True
    self.close_selector()
    return False

  def select(self, view: DrivingView, now: float):
    if view not in DISPLAY_VIEWS or view == self.selected:
      return
    self._selection.store_pending(view, now)
    try:
      self._params.put_int_nonblocking(LAYOUT_PARAM, int(view))
    except Exception:
      # The selected screen remains usable before the native schema is rebuilt.
      pass

  def release(self, rect, point, now: float):
    open_menu = self.menu_open(now)
    if self._pressed_clock and rl.check_collision_point_rec(point, self._clock_rect(rect)):
      self._selector_deadline = None if open_menu else now + SELECTOR_SECONDS
    elif (self.selector_pinned or open_menu) and self._pressed_view is not None:
      view = self._pressed_view
      if rl.check_collision_point_rec(point, self._button_rect(rect, view, self.parked)):
        self.select(view, now)
      self.close_selector()
    self.cancel_press()

  def draw_selector(self, rect, font):
    scale = layout_scale(rect)
    font_size = 31 * scale
    for view, label in zip(DISPLAY_VIEWS, DISPLAY_LABELS, strict=True):
      box = self._button_rect(rect, view, self.parked)
      selected = view == self.selected
      rl.draw_rectangle_rounded(box, .38, 8, ACCENT if selected else SELECTOR_BG)
      if not selected:
        rl.draw_rectangle_rounded_lines_ex(box, .38, 8, 2 * scale, DIVIDER)
      layout_label(label, box.x + box.width / 2, box.y + box.height / 2,
                   font_size, font, SELECTOR_TEXT if selected else INK)

  def draw_summary(self, rect, state, now, font, road_view):
    rl.draw_rectangle_rec(rect, SUMMARY_BG)
    scale = layout_scale(rect)
    top = rect.y + rect.height * .21
    height = rect.height * .49
    left = rl.Rectangle(rect.x + rect.width * .036, top, rect.width * .442, height)
    road_view.render(left, state, now, compact=True)

    box = rl.Rectangle(rect.x + rect.width * .505, top, rect.width * .459, height)
    rl.draw_rectangle_rounded(box, .09, 8, CARD_BG)
    rl.draw_rectangle_rounded_lines_ex(box, .09, 8, 2 * scale, DIVIDER)
    x = box.x + 46 * scale
    right = box.x + box.width - 46 * scale
    layout_label('이번 주행', x, top + height * .17, 52 * scale, font, align='left_center')
    line_y = top + height * .29
    rl.draw_rectangle_rec(rl.Rectangle(x, line_y, right - x, 2 * scale), DIVIDER)

    distance, seconds, speed = self.stats
    metric = state.is_metric
    distance_text = '--' if distance is None else f'{distance / (1000 if metric else 1609.344):.1f} {"km" if metric else "mi"}'
    speed_text = '--' if speed is None else f'{speed * (CV.MS_TO_KPH if metric else CV.MS_TO_MPH):.0f} {"km/h" if metric else "mph"}'
    minutes, sec = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    elapsed_text = f'{hours:d}:{minutes:02d}:{sec:02d}' if hours else f'{minutes:d}:{sec:02d}'
    for i, (label, value) in enumerate((('주행 거리', distance_text), ('주행 시간', elapsed_text), ('평균 속도', speed_text))):
      y = top + height * (.42 + .22 * i)
      layout_label(label, x, y, 39 * scale, font, MUTED, 'left_center')
      layout_label(value, right, y, 56 * scale, font, align='right_center')
