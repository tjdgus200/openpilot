"""Onroad display selection and trip statistics for the PV5 comma 3/3X UI."""
import math
from enum import IntEnum

import pyray as rl

from openpilot.common.constants import CV
from openpilot.system.ui.lib.text_draw import draw_text_ui_style


class DrivingView(IntEnum):
  CAMERA = 0
  ROAD = 1
  MAP = 2
  SUMMARY = 3
  PARKED = 4


DISPLAY_VIEWS = (DrivingView.CAMERA, DrivingView.ROAD, DrivingView.MAP)
LAYOUT_PARAM = 'Pv5CommaDrivingView'
CAR_STATE_AGE = .25
STOP_HOLD_SECONDS = .35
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


def fresh_sample(sm, name: str, started_frame: int, now: float, max_age: float):
  if (sm.seen[name] and sm.valid[name] and sm.alive[name] and sm.recv_frame[name] >= started_frame
      and 0.0 <= now - sm.recv_time[name] <= max_age
      and 0.0 <= now - sm.logMonoTime[name] * 1e-9 <= max_age):
    return sm[name]
  return None


class StopSummary:
  def __init__(self):
    self._started_frame = -1
    self._stopped_since = None

  def update(self, started_frame: int, car_state, now: float) -> bool:
    if self._started_frame != started_frame:
      self._started_frame = started_frame
      self._stopped_since = None
    if car_state is None or not car_state.canValid or car_state.canTimeout:
      self._stopped_since = None
      return False

    raw_speed = float(car_state.vEgoRaw)
    speed = float(car_state.vEgo)
    if not (math.isfinite(raw_speed) and math.isfinite(speed)):
      self._stopped_since = None
      return False
    if car_state.gearShifter == 'park':
      self._stopped_since = None
      return True

    # A rounded cluster value of zero also occurs while creeping. Require the
    # vehicle's standstill flag and raw zero, then let the filter settle.
    if not car_state.standstill or raw_speed != 0 or abs(speed) > .05:
      self._stopped_since = None
      return False
    if self._stopped_since is None or now < self._stopped_since:
      self._stopped_since = now
    return now - self._stopped_since >= STOP_HOLD_SECONDS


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


def render_bottom_bar(rect, font, clock: str, speed: str, unit: str, set_speed: str, steer: float | None):
  scale = layout_scale(rect)
  y = bottom_bar_y(rect)
  height = int(180 * scale)
  rl.draw_rectangle_gradient_v(int(rect.x), int(rect.y + rect.height - height),
                               int(rect.width), height, BAR_CLEAR, BAR_DARK)
  layout_label(clock, rect.x + .51 * rect.width, y, 49 * scale, font)
  x = rect.x + .635 * rect.width
  layout_label(speed, x, y, 80 * scale, font, align='right_center')
  layout_label(unit, x + 16 * scale, y + 10 * scale, 30 * scale, font, MUTED, 'left_center')
  x = rect.x + .775 * rect.width
  layout_label('SET', x, y, 29 * scale, font, MUTED, 'right_center')
  layout_label(set_speed, x + 19 * scale, y, 54 * scale, font, align='left_center')
  if steer is not None:
    layout_label(f'{steer:+.0%}', rect.x + rect.width - 150 * scale, y, 33 * scale, font, MUTED, 'right_center')


class Pv5DrivingLayout:
  def __init__(self):
    self.selected = DrivingView.CAMERA
    self._stop = StopSummary()
    self._trip = TripSummary()
    self._started_frame = -1
    self._pressed_view = None
    self.stats = (None, 0, None)
    self.park_summary_priority = False

  def update(self, state, now: float) -> DrivingView:
    frame = state.started_frame
    if frame != self._started_frame:
      self._started_frame = frame
      try:
        saved = DrivingView(state.params.get_int(LAYOUT_PARAM))
      except Exception:
        # A pre-update native Params build may not know this display key.
        saved = DrivingView.CAMERA
      self.selected = saved if saved in DISPLAY_VIEWS else DrivingView.CAMERA
      self._pressed_view = None
    self.stats = self._trip.update(frame, state.started_time, now, state.sm)
    car_state = fresh_sample(state.sm, 'carState', frame, now, CAR_STATE_AGE)
    stopped = self._stop.update(frame, car_state, now)
    self.park_summary_priority = False
    if getattr(state, 'parked_dashcam_active', False):
      return DrivingView.PARKED
    if stopped and car_state.gearShifter == 'park':
      # Follow the same Park transition that controls inference and brightness.
      selfdrive = fresh_sample(state.sm, 'selfdriveState', frame, now, CAR_STATE_AGE)
      self.park_summary_priority = selfdrive is not None and selfdrive.parkedDashcamBlocking
    return DrivingView.SUMMARY if stopped else self.selected

  @staticmethod
  def _button_rect(rect, view: DrivingView):
    return rl.Rectangle(rect.x + (.17 + .091 * view) * rect.width,
                        bottom_bar_y(rect) - 33 * layout_scale(rect),
                        .085 * rect.width, 66 * layout_scale(rect))

  def _hit(self, rect, point):
    for view in DISPLAY_VIEWS:
      if rl.check_collision_point_rec(point, self._button_rect(rect, view)):
        return view
    return None

  def cancel_press(self):
    self._pressed_view = None

  def press(self, rect, point) -> bool:
    self._pressed_view = self._hit(rect, point)
    return self._pressed_view is not None

  def release(self, rect, point, params):
    if self._pressed_view is not None and self._pressed_view == self._hit(rect, point):
      if self.selected != self._pressed_view:
        self.selected = self._pressed_view
        try:
          params.put_int_nonblocking(LAYOUT_PARAM, int(self.selected))
        except Exception:
          # The selected screen remains usable before the native schema is rebuilt.
          pass
    self.cancel_press()

  def draw_selector(self, rect, font):
    scale = layout_scale(rect)
    for view, label in zip(DISPLAY_VIEWS, ('카메라', 'HUD 도로', '네이버 지도'), strict=True):
      box = self._button_rect(rect, view)
      selected = view == self.selected
      rl.draw_rectangle_rounded(box, .38, 8, ACCENT if selected else SELECTOR_BG)
      if not selected:
        rl.draw_rectangle_rounded_lines_ex(box, .38, 8, 2 * scale, DIVIDER)
      layout_label(label, box.x + box.width / 2, box.y + box.height / 2,
                   31 * scale, font, SELECTOR_TEXT if selected else INK)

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
