"""Low-rate, display-only road scene shared by the PV5 road and stopped trip views."""
import math
from itertools import islice

import pyray as rl

from openpilot.common.constants import CV
from openpilot.common.pv5_lane_display import pv5_oem_lane_codes
from openpilot.selfdrive.ui.onroad.pv5_driving_view import fresh_sample
from openpilot.selfdrive.ui.radar_display import select_radar_display_points
from openpilot.system.ui.lib.text_draw import draw_text_ui_style


BACKGROUND = rl.Color(21, 33, 40, 255)
LANE = rl.Color(174, 223, 214, 255)
UNKNOWN = rl.Color(124, 149, 154, 255)
PATH = rl.Color(63, 139, 125, 255)
TRACK = rl.Color(126, 184, 211, 255)
LEAD = rl.Color(149, 232, 190, 255)
EGO = rl.Color(218, 230, 228, 255)
WINDSHIELD = rl.Color(62, 84, 91, 255)


def _point(rect, forward, right):
  # Model lateral increases to the right, while radar yRel increases to the left.
  if not (0 <= forward <= 65 and abs(right) <= 12):
    return None
  perspective = 12 / (12 + forward)
  x = rect.x + rect.width * (.5 + right * .082 * perspective)
  if not rect.x + 6 <= x <= rect.x + rect.width - 6:
    return None
  return rl.Vector2(x, rect.y + rect.height * (.14 + .78 * perspective))


def _line_geometry(rect, line, code, segments, dots):
  xs, ys = line.x, line.y
  if len(xs) != len(ys):
    return
  prev = None
  for index in range(min(len(xs), 33)):
    x, y = xs[index], ys[index]
    current = _point(rect, x, y)
    if prev is not None and current is not None and x > prev[0]:
      start, lateral, a = prev
      if code == 1:
        segments.append((a, current))
      elif code == 0:
        # Same distance-based paint and gap lengths as the onroad lane renderer.
        dash = math.floor(start / 9.4) * 9.4
        while dash < x:
          lo, hi = max(start, dash), min(x, dash + 5.2)
          if hi > lo:
            slope = (y - lateral) / (x - start)
            p = _point(rect, lo, lateral + slope * (lo - start))
            q = _point(rect, hi, lateral + slope * (hi - start))
            if p is not None and q is not None:
              segments.append((p, q))
          dash += 9.4
      else:
        # The model has located the line but the type of paint is unconfirmed.
        dots.append(current)
    prev = (x, y, current) if current is not None else None


def _road_caption(ui, now, car):
  road_name = ''
  speed = car.speedLimit if car is not None and car.canValid and not car.canTimeout else 0
  nav = fresh_sample(ui.sm, 'carrotNavi', ui.started_frame, now, 6.)
  if nav is not None and nav.connected and nav.schemaVersion == 1:
    def current(item):
      stamp = item.meta.receivedMonoTimeNanos
      return item.meta.present and stamp > 0 and 0 <= now - stamp * 1e-9 <= 6.

    if current(nav.vehicle):
      road_name = ' '.join(nav.vehicle.roadName.split())
    if not (0 < speed <= 200) and current(nav.speed) and nav.speed.roadLimitValid:
      limit = nav.speed.roadLimitKph
      if 0 < limit <= 200 and limit % 10 == 0:
        speed = limit
  if len(road_name) > 16:
    road_name = road_name[:15] + '…'
  limit_text = ''
  if 0 < speed <= 200:
    limit_text = f'제한 {speed:.0f} km/h' if ui.is_metric else f'제한 {speed * CV.KPH_TO_MPH:.0f} mph'
  return '  ·  '.join(t for t in (road_name, limit_text) if t)


def _radar_ok(errors):
  return not (errors.canError or errors.radarFault or errors.wrongConfig or errors.radarUnavailableTemporary)


class Pv5RoadView:
  """Cache screen coordinates only; no IPC client, camera buffer or render texture."""
  def __init__(self):
    self._drive_view = None
    self._key = None
    self._sample_time = -math.inf
    self._segments = []
    self._path = []
    self._unknown = []
    self._tracks = []
    self._lead = None
    self._caption = ''

  def _sample(self, rect, ui, now):
    def sample(name, age):
      return fresh_sample(ui.sm, name, ui.started_frame, now, age)

    self._segments.clear()
    self._path.clear()
    self._unknown.clear()
    self._tracks.clear()
    car = sample('carState', .5)
    self._caption = _road_caption(ui, now, car)
    codes = pv5_oem_lane_codes(car, int(now * 1e9)) if car is not None else (-1, -1)
    model = sample('modelV2', .5)
    if model is not None:
      for index in range(min(4, len(model.laneLines), len(model.laneLineProbs))):
        if .4 <= model.laneLineProbs[index] <= 1.:
          code = codes[index - 1] if index in (1, 2) else -1
          _line_geometry(rect, model.laneLines[index], code, self._segments, self._unknown)
      _line_geometry(rect, model.position, 1, self._path, self._unknown)

    radar = sample('radarState', .35)
    lead = radar.leadOne if radar is not None and radar.leadOne.status else None
    if lead is not None and lead.radar and not _radar_ok(radar.radarErrors):
      lead = None
    self._lead = _point(rect, lead.dRel, -lead.yRel) if lead is not None and lead.dRel > 0 else None
    tracks = sample('liveTracks', .2)
    if tracks is not None and _radar_ok(tracks.errors):
      display_points = select_radar_display_points(ui.sm, 3, now=now, started_frame=ui.started_frame)
      points = tracks.points if display_points is None else display_points
      for obj in islice(points, 64):
        if obj.dRel <= 0 or (display_points is None and not obj.measured):
          continue
        # Only the control stream shares the lead's track ID namespace.
        if display_points is None and self._lead is not None and lead.radar and obj.trackId == lead.radarTrackId:
          continue
        p = _point(rect, obj.dRel, -obj.yRel)
        if p is not None:
          self._tracks.append(p)

  def render(self, rect, ui, now, compact=False, target_fps=None):
    if not compact:
      if self._drive_view is None:
        from openpilot.selfdrive.ui.onroad.pv5_hud_road import Pv5HudRoadView
        self._drive_view = Pv5HudRoadView()
      return self._drive_view.render(rect, ui, now, target_fps)
    self.close()
    scale = min(rect.width / 940, rect.height / 480)
    if scale <= 0:
      return
    key = (ui.started_frame, rect.x, rect.y, rect.width, rect.height)
    if self._key != key or not 0 <= now - self._sample_time < .25:
      self._sample(rect, ui, now)
      self._key, self._sample_time = key, now
    for p, q in self._path:
      rl.draw_line_ex(p, q, 5 * scale, PATH)
    for p, q in self._segments:
      rl.draw_line_ex(p, q, 3.5 * scale, LANE)
    for p in self._unknown:
      rl.draw_circle_v(p, max(1., 2.2 * scale), UNKNOWN)
    for p in self._tracks:
      rl.draw_circle_v(p, max(2., 6 * scale), TRACK)
    if self._lead is not None:
      size = 15 * scale
      rl.draw_rectangle_rounded(rl.Rectangle(self._lead.x-size/2, self._lead.y-size/2, size, size), .3, 4, LEAD)

    x = rect.x + rect.width * .5
    y = rect.y + rect.height * .92
    w, h = 36 * scale, 57 * scale
    rl.draw_rectangle_rounded(rl.Rectangle(x-w/2, y-h, w, h), .25, 6, EGO)
    rl.draw_rectangle_rounded(rl.Rectangle(x-.36*w, y-.79*h, .72*w, .38*h), .18, 4, WINDSHIELD)
    if not (self._segments or self._unknown or self._tracks or self._lead):
      draw_text_ui_style('표시할 차선·물체 없음', x, rect.y+rect.height*.5, 25*scale, rl.LIGHTGRAY,
                         align='center', y_offset=0, border_width=0, shadow_offset=0)
    if self._caption:
      draw_text_ui_style(self._caption, rect.x+18*scale, rect.y+12*scale, 30*scale, rl.WHITE,
                         align='left_top', y_offset=0, border_width=0, shadow_offset=0)

  def close(self):
    if self._drive_view is not None:
      self._drive_view.close()
      self._drive_view = None
