"""Onroad display selection and trip statistics for the PV5 comma 3/3X UI."""
import math
import time
from enum import IntEnum

import pyray as rl

from openpilot.common.constants import CV
from openpilot.selfdrive.ui.carrot_param_cache import TimedSnapshotCache
from openpilot.system.ui.lib.text_draw import draw_text_ui_style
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
LAYOUT_PARAM = 'Pv5CommaDrivingView'
CAR_STATE_AGE = .25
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
DEVICE_STATE_MAX_AGE = 1.5
HEALTH_UNKNOWN = rl.Color(155, 160, 165, 255)
HEALTH_NORMAL = rl.Color(255, 255, 255, 255)
HEALTH_CAUTION = rl.Color(255, 210, 80, 255)
HEALTH_DANGER = rl.Color(255, 80, 80, 255)
HEALTH_LABELS = ('CPU', 'MEM', '온도')
CLOCK_ANCHOR = .48
WHEEL_ANCHOR = .95
SELECTOR_SECONDS = 5.0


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


def comma_control_status(car_state, car_control) -> tuple[bool | None, bool | None]:
  if car_state is None or car_control is None or not car_state.canValid or car_state.canTimeout:
    return None, None
  # longActive already accounts for openpilot ownership and longitudinal override.
  return car_control.latActive, car_control.longActive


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


def _control_caption(active: bool | None) -> str:
  if active is None:
    return '--'
  return 'ON' if active else 'OFF'


def render_bottom_bar(rect, font, clock: str, speed: str, unit: str, set_speed: str, steer: float | None, *,
                      health=(), control_status=(None, None), menu_available: bool = False, solid_background: bool = False,
                      set_speed_scale: float = 1.0, set_speed_direction: int = 0):
  scale = layout_scale(rect)
  y = bottom_bar_y(rect)
  if not solid_background:
    height = int(180 * scale)
    rl.draw_rectangle_gradient_v(int(rect.x), int(rect.y + rect.height - height),
                                 int(rect.width), height, BAR_CLEAR, BAR_DARK)
  size = BAR_CLOCK_SIZE * scale
  if health:
    header_y = y - 51 * scale
    for i, (label, (value, color)) in enumerate(zip(HEALTH_LABELS, health, strict=True)):
      x = rect.x + (.15 + .10 * i) * rect.width
      layout_label(label, x, header_y, 24 * scale, font, MUTED)
      layout_label(value, x, y, size, font, color)
    clock_x = rect.x + CLOCK_ANCHOR * rect.width
    layout_label(clock, clock_x, y, size, font)
    if menu_available:
      top = rl.Vector2(clock_x, header_y - 5 * scale)
      rl.draw_line_ex(rl.Vector2(clock_x - 9 * scale, header_y + 3 * scale), top, 2 * scale, MUTED)
      rl.draw_line_ex(top, rl.Vector2(clock_x + 9 * scale, header_y + 3 * scale), 2 * scale, MUTED)
    speed_x = rect.x + .65 * rect.width
    layout_label(speed, speed_x, y, 80 * scale, font)
    layout_label(unit, speed_x + .047 * rect.width, y + 10 * scale, 30 * scale, font, MUTED, 'left_center')
    lateral, longitudinal = control_status
    set_x = rect.x + .82 * rect.width
    layout_label(f'SET  크루즈 {_control_caption(longitudinal)}', set_x, header_y, 24 * scale, font, ACCENT if longitudinal else MUTED)
    layout_label(set_speed, set_x, y, 54 * scale * set_speed_scale, font)
    if set_speed_direction:
      arrow_x = set_x + 78 * scale
      tip = rl.Vector2(arrow_x, y - set_speed_direction * 6 * scale)
      base_y = y + set_speed_direction * 3 * scale
      rl.draw_line_ex(rl.Vector2(arrow_x - 8 * scale, base_y), tip, 3 * scale, ACCENT)
      rl.draw_line_ex(tip, rl.Vector2(arrow_x + 8 * scale, base_y), 3 * scale, ACCENT)
    wheel_x = rect.x + WHEEL_ANCHOR * rect.width
    layout_label(f'조향 {_control_caption(lateral)}', wheel_x, header_y, 24 * scale, font, ACCENT if lateral else MUTED)
    return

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
    self.solid_bottom_bar = False
    self.stats = (None, 0, None)
    self.park_summary_priority = False

  @property
  def selected(self) -> DrivingView:
    return self._selection.value

  @property
  def info_bar_only(self) -> bool:
    return self.selected == DrivingView.INFO_BAR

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
    self.parked = getattr(state, 'parked_dashcam_active', False)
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
    return rl.Rectangle(rect.x + (.205 + .121 * view) * rect.width,
                        bottom_bar_y(rect) - (128 if parked else 141) * scale,
                        .106 * rect.width, 66 * scale)

  @staticmethod
  def _clock_rect(rect):
    scale = layout_scale(rect)
    return rl.Rectangle(rect.x + CLOCK_ANCHOR * rect.width - 149 * scale,
                        bottom_bar_y(rect) - 63 * scale, 298 * scale, 108 * scale)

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
    return (rect.x + .05 * rect.width - width / 2, bottom_bar_y(rect) - height / 2 - 12 * scale,
            width, height)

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

  def release(self, rect, point, now: float):
    open_menu = self.menu_open(now)
    if self._pressed_clock and rl.check_collision_point_rec(point, self._clock_rect(rect)):
      self._selector_deadline = None if open_menu else now + SELECTOR_SECONDS
    elif (self.selector_pinned or open_menu) and self._pressed_view is not None:
      view = self._pressed_view
      if rl.check_collision_point_rec(point, self._button_rect(rect, view, self.parked)) and self.selected != view:
        self._selection.store_pending(view, now)
        try:
          self._params.put_int_nonblocking(LAYOUT_PARAM, int(view))
        except Exception:
          # The selected screen remains usable before the native schema is rebuilt.
          pass
      self.close_selector()
    self.cancel_press()

  def draw_selector(self, rect, font):
    scale = layout_scale(rect)
    font_size = 31 * scale
    for view, label in zip(DISPLAY_VIEWS, ('카메라', 'HUD 도로', '네이버 지도', '카메라+레이더', '일반각+광각', '정보 바만'), strict=True):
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
    top = rect.y + rect.height * .23
    height = rect.height * .50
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
