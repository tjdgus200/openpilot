"""PV5 AR external display. No vehicle commands, model changes or independent subscriptions.

Driving group, guidance and placement adapted from WIP-FR cluster_layout3(.py/_draw.py)
and cluster_ar_draw.py at leehyuk1108/carrotpilot c58a322c7efd4be3c740fb752946374ec5dfe49b.
Copyright (c) 2018, Comma.ai, Inc. MIT, see LICENSE.
"""
from __future__ import annotations

import math
import time
from collections import deque

import pyray as rl

from cluster_config import CLUSTER_SCREEN_MODE_FULLSCREEN_3D
from cluster_display import display_speed, format_navi_distance, format_radar_distance, speed_unit
from cluster_nav_drive import BUMP_CODE, WARNING_RANGE_M, NaviPositionProgress, navigation_for_display, road_warning, route_progress
from cluster_renderer import NAVI_TURN_LEFT_TYPES, NAVI_TURN_RIGHT_TYPES, rl_color
from hud_ar_ev import draw_ev
from hud_ar_road import ArRoadSource, View
from hud_ar_scene import BG, GREEN, WHITE, Canvas, draw_route, draw_scene
from hud_camera import RemoteRoadCamera, WIDTH, HEIGHT
from hud_navi import MAP_KEY

RECT = (0, 0, 1920, 480)
MUTED = (183, 198, 216)
BLUE = (114, 189, 255)
OVER = (255, 92, 108)
PILL = (5, 11, 22, 220)
CAMERA_SHARE_WINDOW_S = 5
CAMERA_SHARE_MAX_DRAWS = 600
SPEED_BAR_MAX_KPH = 140


def _text(ui, text, x, y, size, color=WHITE, width=None):
  if width is not None:
    text = ui._ellipsize_text(text, size, width)
  ui._draw_text_with_stroke(text, x, y, size, color, (5, 10, 19), 2 if size > 35 else 1, anchor='center')


def _speed(value, metric):
  if value is None or not math.isfinite(value) or value < 0:
    return None
  return int(math.floor(display_speed(value, metric) + .5))


def _label_position(placed, origin, half, height, bounds, mark, centre):
  """First try below the mark, then clear the occupied rectangles on its own side."""
  left, top, right, bottom = bounds
  start = min(mark.y + 5., bottom - height)
  outward = -1 if mark.x < centre else 1
  side = mark.kind in ('side', 'cutin')
  for cy in (start, start + height + 5):
    if cy < top or cy + height > bottom:
      continue
    obstacles = [(px, pw) for px, py, pw, ph in placed if cy < py + ph + 3 and cy + height + 3 > py]
    if side and cy < mark.y:
      obstacles.append((mark.x, mark.half_width))
    for direction in (outward, -outward):
      cx = origin
      for px, pw in sorted(obstacles, reverse=direction < 0):
        if abs(cx - px) < half + pw + 3:
          cx = px + direction * (half + pw + 3)
      if left + half <= cx <= right - half and (not side or (cx - centre) * outward >= 0):
        return cx, cy
  return None


def _road_labels(ui, lens, marks, *, top=120, bottom=458):
  """Place speed directly under its distance. Leave the stop, lead and cut-ins first choice of space."""
  if not marks:
    return
  left, _, width, _ = lens.picture()
  left, right = left + 6, left + width - 6
  centre = next((m.x for m in marks if m.kind == 'lead' and left <= m.x <= right), 960.)
  placed, lines, labels = [], [], []
  for mark in sorted(marks, key=lambda m: (m.kind == 'side', m.kind == 'cutin', m.distance)):
    x, y = mark.x, mark.y
    if not (left <= x <= right and top < y < 476):
      continue
    side = mark.kind in ('side', 'cutin')
    if side:
      line_left, line_right = max(left, x - mark.half_width), min(right, x + mark.half_width)
      weight = 3.5 if mark.kind == 'cutin' else 2.
      lines.append((line_left, y, line_right, y, weight, rl_color(mark.tone)))
    size = 19 if mark.kind == 'side' else 22 if side else 28
    rows = [(format_radar_distance(mark.distance, ui.is_metric), size)]
    speed = _speed(mark.speed_kph, ui.is_metric)
    if speed is not None:
      rows.append((f'{speed} {speed_unit(ui.is_metric)}', size - (2 if side else 5)))
    half = max(ui._measure_text(label, font)[0] for label, font in rows) * .5 + 4.
    height = sum(font + 2 for _, font in rows)
    origin = min(right - half, max(left + half, x))
    position = _label_position(placed, origin, half, height, (left, top, right, bottom), mark, centre)
    if position is None:
      continue
    cx, cy = position
    if side and (abs(cx - x) > half or cy > y + 6):
      edge = line_right if cx > x else line_left
      end = max(cx - half + 2, min(cx + half - 2, x))
      lines.append((edge, y, end, cy + 2, 1.5, rl_color(mark.tone, 185)))
    placed.append((cx, cy, half, height))
    for label, font in rows:
      labels.append((label, cx, cy + font * .5, font, mark.tone))
      cy += font + 2
  # Paint ordinary traffic first so its lines never cover orange marks or the figures.
  for x0, y0, x1, y1, weight, color in reversed(lines):
    rl.draw_line_ex(rl.Vector2(x0, y0), rl.Vector2(x1, y1), weight, color)
  for item in labels:
    _text(ui, *item)


def _driving(ui, state, now):
  metric, ko = ui.is_metric, ui.language == 'ko'
  kph = state.display_speed_kph if state.display_speed_kph is not None else state.speed_kph
  speed = _speed(kph, metric)
  cruise = _speed(state.cruise_kph, metric)
  active = state.cruise_display_state == 'engaged' and bool(cruise)
  speed_info = None
  phone = state.navi_live if state.external_nav_active else None
  if (phone is not None and phone.speed is not None and not (phone.vehicle and phone.vehicle.virtual_gps)
      and 0 <= now - phone.speed.meta.received_mono_s < 3.):
    speed_info = phone.speed
  warning = road_warning(speed_info)
  other = state.road_warning_fallback
  if other and 0 < other[1] <= WARNING_RANGE_M and (not warning or other[1] < warning[1]):
    warning = other
  bump = warning and warning[0] == BUMP_CODE
  limit = _speed((warning[2] if warning and not bump else None) or state.posted_speed_limit_kph, metric)
  over = speed is not None and limit and speed > limit
  color = OVER if over else WHITE
  # Coordinates use the 1920 x 480 canvas. The narrowest side margin is 535 px.
  _text(ui, str(speed) if speed is not None else '--', 270, 90, 148, color)
  _text(ui, speed_unit(metric), 270, 166, 23, MUTED)
  _text(ui, 'SET', 111, 214, 29, GREEN if active else MUTED)
  _text(ui, str(cruise) if cruise else '--', 231, 211, 64, WHITE if active else MUTED)
  ui._draw_driving_mode_indicator(state, center_x=398, center_y=212)

  # Saturate the gauge only. Keep the measured, set and posted numbers intact.
  start, span = 60, 420
  maximum = _speed(SPEED_BAR_MAX_KPH, metric)
  def pos(value):
    return start + round(span * min(1., (value or 0) / maximum))

  rl.draw_rectangle(start, 255, span, 9, rl_color((71, 83, 97)))
  if active:
    rl.draw_rectangle(start, 255, pos(cruise) - start, 9, rl_color((151, 166, 183)))
  rl.draw_rectangle(start, 255, pos(speed) - start, 9, rl_color(color))
  # Distinguish the two marks even when SET and the road limit coincide.
  if limit:
    rl.draw_rectangle(pos(limit) - 2, 248, 5, 13, rl_color(OVER))
  if cruise:
    rl.draw_rectangle(pos(cruise) - 2, 259, 5, 12, rl_color(WHITE))
  for value in (*range(0, maximum, 20 if metric else 15), maximum):
    _text(ui, str(value), pos(value), 289, 22, MUTED)

  if limit:
    rl.draw_circle(84, 370, 54, rl_color((225, 29, 72)))
    rl.draw_circle(84, 370, 44, rl.WHITE)
    ui._draw_text(str(limit), 84, 370, 39 if limit >= 100 else 50, (17, 24, 39), anchor='center')
  # Reserve the sign column when present. A bump can have no posted limit.
  center = 335 if limit else 270
  for idx in range(4):
    lit = active and idx < (state.cruise_gap or 0)
    ui._rounded_rect(center - 164 + 84 * idx, 320, 76, 18, 9, WHITE if lit else (59, 71, 86))
  if warning:
    label = ('과속방지턱' if ko else 'Speed bump') if bump else ('단속 구간' if ko else 'Enforcement')
    y = 368 if getattr(state, 'pv5_stop_motion', None) is not None else 385
    _text(ui, label, center - 81, y, 22, MUTED, 158)
    _text(ui, format_navi_distance(warning[1], metric), center + 80, y, 36, WHITE, 157)
  ui._draw_pv5_stop_motion(state, center - 135, 410)


def _navigation(ui, state, navi, now, inset):
  ko = ui.language == 'ko'
  turn = state.vehicle_navi_turn or (navi.current if navi else None)
  following = navi.next if navi and not state.vehicle_navi_turn else None
  if turn:
    ui._rounded_rect(716, 14 + inset, 488, 82, 30, PILL)
    ui._draw_nav_drive_turn(turn.turn_type, 759, 55 + inset, BLUE)
    _text(ui, format_navi_distance(turn.distance_m, ui.is_metric), 866, 54 + inset, 40, WHITE, 154)
    line = getattr(turn, 'road_name', '') or turn.main_text
    second = turn.main_text if line != turn.main_text else ''
    _text(ui, line, 1066, (41 if second else 54) + inset, 24, WHITE, 234)
    if second:
      _text(ui, second, 1066, 70 + inset, 19, MUTED, 230)
    if following:
      ui._rounded_rect(847, 98 + inset, 226, 48, 18, PILL)
      _text(ui, '다음' if ko else 'Next', 888, 122 + inset, 18, MUTED)
      ui._draw_navi_turn_icon(following.turn_type, 933, 122 + inset, 32)
      _text(ui, format_navi_distance(following.distance_m, ui.is_metric), 1003, 122 + inset, 23, WHITE, 106)

  route = navi.route if navi else None
  if route is None or route.remaining_distance_m <= 0:
    return
  elapsed = now - route.meta.received_mono_s
  if not 0 <= elapsed < route.remaining_time_s:
    return
  remaining = route.remaining_time_s - elapsed
  eta = time.strftime('%H:%M', time.gmtime(time.time() + 9 * 3600 + remaining))
  prefix, unit = ('도착', '분') if ko else ('ETA', ' min')
  ui._rounded_rect(742, 395, 436, 72, 28, PILL)
  _text(ui, f'{prefix} {eta}  ({math.ceil(remaining / 60)}{unit})', 879, 425, 23, WHITE, 246)
  _text(ui, format_navi_distance(route.remaining_distance_m, ui.is_metric), 1080, 425, 25, WHITE, 144)
  progress = route_progress(route)
  if progress is not None:
    rl.draw_rectangle(778, 450, 364, 5, rl_color((71, 83, 97)))
    rl.draw_rectangle(778, 450, round(364 * progress), 5, rl_color(BLUE))
    if state.nav_drive_traffic and navi.status and navi.status.guidance_active:
      fraction, segments = state.nav_drive_traffic
      for i, (start, level) in enumerate(segments):
        begin = max(start, fraction)
        end = segments[i + 1][0] if i + 1 < len(segments) else 1.
        if 0 <= begin < end <= 1 and level in (1, 2, 3):
          ink = ((36, 207, 95), (255, 171, 47), (250, 72, 76))[level - 1]
          rl.draw_rectangle(778 + round(364 * begin), 450, round(364 * (end - begin)), 5, rl_color(ink))


def _turn_hint(turn):
  if turn is None or turn.turn_type not in (*NAVI_TURN_LEFT_TYPES, *NAVI_TURN_RIGHT_TYPES):
    return None
  return turn.distance_m, turn.turn_type in NAVI_TURN_RIGHT_TYPES


class ArPanel:
  """Owned by HealthRenderer while this mode is active. Video and drawing share one snapshot."""

  def __init__(self):
    self.camera = RemoteRoadCamera()
    self.video = None
    self.retry_video = 0.
    self.roads = ArRoadSource()
    self.nav = NaviPositionProgress()
    self.canvas = Canvas()
    self.last_image = False
    self.last_overlay = False
    self._camera_picture = None
    self._hq_requested = False
    self._camera_draws = deque()
    self._hevc_draws = 0

  def close(self):
    self._close_video()
    self.camera.close()
    self.canvas.close()
    self.roads.reset()

  def _close_video(self):
    video, self.video = self.video, None
    if video is not None:
      video.close()

  def _video_frame(self, snapshot, now):
    field = 'pv5_ar_wide_hevc' if self.camera.is_wide else 'pv5_ar_hevc'
    session = snapshot[1].get(field) if snapshot is not None else None
    if self.video is not None and self.video.session != session:
      self._close_video()
    if type(session) is not int or not 0 < session < 2**31 or now < self.retry_video:
      return None
    try:
      if self.video is None:
        from hud_ar_stream import RoadView
        self.video = RoadView(session)
      return self.video.prepare(snapshot, now)
    except Exception:
      self._close_video()
      self.retry_video = now + 2.
      return None

  def _picture(self, snapshot, now):
    self._camera_picture = None
    params = snapshot[1].get('params', {}) if snapshot is not None else {}
    wide = params.get('Pv5ArWideCamera') == 'MQ=='
    self._hq_requested = params.get('Pv5ArHighQuality') == 'MQ=='
    if self.camera.is_wide != wide:
      self._camera_draws.clear()
      self._hevc_draws = 0
      self._close_video()
      self.retry_video = 0.
      self.camera.select_stream(wide)
    capture = self._video_frame(snapshot, now)
    if capture is not None:
      return self._project(capture, self.video.texture, capture[3:], now, 'HEVC')
    if not self.camera.prepare(snapshot):
      return None
    display = self.camera.display_frame
    if display is None or display[4] != wide or not self.camera.texture.id:
      return None
    fid, stamp, width, height, _ = display
    captured = self.camera.last_frame[2]
    capture = fid, round(captured * 1e9), stamp, width, height
    return self._project(capture, self.camera.texture, (WIDTH, HEIGHT), now, 'JPEG')

  def _project(self, capture, texture, size, now, codec):
    wide = self.camera.is_wide
    view = View.for_frame(capture[3], capture[4], RECT, wide=wide)
    if view is None:
      return None
    match = self.roads.scene(capture, RECT, now, wide=wide)
    lens = match[1] if match else view
    rl.draw_texture_pro(texture, rl.Rectangle(0, 0, *size), rl.Rectangle(*lens.picture()),
                        rl.Vector2(0., 0.), 0., rl.WHITE)
    self._camera_picture = codec, size, capture[2]
    return match or (None, lens)

  def _draw_camera_status(self, ui, now, inset):
    ko = ui.language == 'ko'
    picture = self._camera_picture
    if picture is None:
      label = '영상 없음' if ko else 'No camera frame'
    else:
      codec, (width, height), stamp = picture
      elapsed = now - stamp
      age = f'~{elapsed * 1000:.0f} ms' if math.isfinite(elapsed) and elapsed >= 0 else '-- ms'
      label = f'{codec} {width}×{height} · {age}'

    details = []
    if self._hq_requested:
      # Count HUD draws, including JPEG fallback and draws without a picture.
      # A held texture still represents the picture on screen for that draw.
      draws = self._camera_draws
      while draws and (now - draws[0][0] >= CAMERA_SHARE_WINDOW_S or len(draws) >= CAMERA_SHARE_MAX_DRAWS):
        _, hevc = draws.popleft()
        self._hevc_draws -= hevc
      hevc = picture is not None and picture[0] == 'HEVC'
      draws.append((now, hevc))
      self._hevc_draws += hevc
      seconds = '초' if ko else 's'
      details.append(f'HEVC {CAMERA_SHARE_WINDOW_S}{seconds} {self._hevc_draws / len(draws):.0%}')
    elif self._camera_draws:
      self._camera_draws.clear()
      self._hevc_draws = 0

    call = getattr(ui, '_model_call', None)
    if call is not None and now < call[1]:
      details.append(f'COMMA {call[0]:.1f} ms')
    status = ' · '.join([label, *details])
    # This line may include both the HEVC share and the model call time.
    # Fit the complete reading inside the smaller side margin, including units.
    size = 16 if len(details) > 1 else 18
    width, _ = ui._measure_text(status, size)
    if width > 464:
      size *= 450 / width
    _text(ui, status, 274, 443, size, MUTED, 470)

  def draw(self, ui, state, lights, battery, snapshot, sm, now, inset):
    if sm is not None:
      self.roads.update(sm, now)
    else:
      self.roads.reset()
    navi = navigation_for_display(state, self.nav, now, True)
    if (state.vehicle_navi_turn or (navi and navi.status and not navi.status.route_present)
        or (navi and navi.vehicle and navi.vehicle.virtual_gps)
        or (navi and any(obj and obj.meta.received_mono_s > now for obj in (navi.vehicle, navi.current, navi.next, navi.route)))):
      navi = None
    turn = state.vehicle_navi_turn or (navi.current if navi else None)
    rl.clear_background(rl_color(BG))
    try:
      frame = self._picture(snapshot, now)
    except (AttributeError, KeyError, ValueError, TypeError, OverflowError, OSError):
      # Malformed or missing optional video must never cover vehicle alerts.
      frame = None
    self.last_image = frame is not None
    self.last_overlay = frame is not None and frame[0] is not None
    if frame:
      road, lens = frame
      marks = draw_scene(self.canvas, lens, road, state, _turn_hint(turn), now)
      _road_labels(ui, lens, marks, top=152 + inset if turn else 120,
                   bottom=390 if navi and navi.route else 458)
    else:
      if self.camera.is_wide:
        waiting = '초광각 영상 대기' if ui.language == 'ko' else 'Waiting for ultra-wide camera'
      else:
        waiting = '전방 영상 대기' if ui.language == 'ko' else 'Waiting for road camera'
      _text(ui, waiting, 960, 247, 30, MUTED)
    if state.cruise_display_state == 'engaged':
      rl.draw_rectangle_gradient_v(0, 406, 1920, 74, rl_color(GREEN, 0), rl_color(GREEN, 30))
    dashboard = state.navi_dashboard
    map_visible = False
    # A navigation reconnect can reuse the previous stream's sequence numbers.
    # Never let the media cache turn an old session into a current map.
    session = navi.session_id if navi is not None else None
    if session != getattr(self, '_map_session', None):
      self._map_session = session
      if MAP_KEY in ui._navi_media_textures:
        ui._unload_navi_media_texture(ui._navi_media_textures.pop(MAP_KEY))
    if (session and ui._navi_map_frame_present(dashboard) and session == dashboard.session_id
        and dashboard.map_frame_age_ms is not None and 0 <= dashboard.map_frame_age_ms < 1500
        and state.external_nav_active and not self.nav.cancelled and not state.vehicle_navi_turn):
      picture = next((f for f in dashboard.media if f.key == MAP_KEY and f.present), None)
      if picture is not None:
        map_visible = ui._draw_navi_media(picture, rl.Rectangle(1418, 94 + inset, 418, 270 - inset), cover=False)
    if not map_visible and navi is not None and draw_route(self.canvas, navi):
      self.canvas.draw()
      map_visible = True
    _driving(ui, state, now)
    _navigation(ui, state, navi, now, inset)
    draw_ev(ui, battery, True, inset, expanded=not map_visible)
    self._draw_camera_status(ui, now, inset)
    for side, lit in zip(('left', 'right'), lights, strict=True):
      ui._draw_turn_signal(side, lit, show_inactive=False)
    ui._draw_driving_popup(state, CLUSTER_SCREEN_MODE_FULLSCREEN_3D)
