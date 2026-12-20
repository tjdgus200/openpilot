"""Full-screen PV5 navigation view."""
from collections import ChainMap
from concurrent.futures import ThreadPoolExecutor
import math
import os
from threading import Event
import time

import pyray as rl

from openpilot.cereal import messaging
from openpilot.selfdrive.ui.onroad.pv5_navigation_basemap import CachedBasemap
from openpilot.selfdrive.ui.onroad.pv5_navigation_state import NavigationDisplayState, live_naver, naver_guidance, vehicle_guidance
from openpilot.selfdrive.ui.onroad.pv5_phone_map import PhoneMapView
from openpilot.system.ui.lib.application import FontWeight, gui_app
from openpilot.system.ui.lib.text_draw import draw_text_ui_style

SAMPLE_INTERVAL = 0.2
MAP_SERVICES = ("gpsLocation", "navInstructionCarrot", "navRoute")

BACKGROUND = (15, 24, 32, 255)
PANEL = (6, 15, 24, 236)
ROUTE = (100, 237, 184, 255)
ROUTE_EDGE = (27, 96, 75, 255)
MUTED = (182, 201, 215, 255)


def _lower_tile_worker_priority():
  if hasattr(os, "getpriority"):
    try:
      os.setpriority(os.PRIO_PROCESS, 0, max(os.getpriority(os.PRIO_PROCESS, 0), 15))
    except OSError:
      pass


class _NavigationSubscriptions:
  def __init__(self, shared):
    self._shared = shared
    self._map = messaging.SubMaster(list(MAP_SERVICES))
    self.seen = ChainMap(self._map.seen, shared.seen)
    self.valid = ChainMap(self._map.valid, shared.valid)
    self.recv_time = ChainMap(self._map.recv_time, shared.recv_time)
    self.logMonoTime = ChainMap(self._map.logMonoTime, shared.logMonoTime)

  def __getitem__(self, service):
    return self._map[service] if service in MAP_SERVICES else self._shared[service]

  def update(self):
    self._map.update(0)


class Pv5NavigationView:
  def __init__(self):
    self._state = NavigationDisplayState()
    self._display = None
    self._sample_key = None
    self._sample_time = -math.inf
    self._worker = self._pending = None
    self._retiring = None
    self._basemap = CachedBasemap()
    self._road_layer = self._texture = None
    self._retry_at = 0.
    self._active = False
    self._phone = PhoneMapView()
    self._subscriptions = None
    self._road_uploaded_at = 0.

  def deactivate(self):
    if not self._active:
      return
    self._active = False
    self._phone.deactivate()
    self._deactivate_fallback()
    self._subscriptions = None
    self._sample_time = -math.inf

  def _deactivate_fallback(self):
    if self._sample_key is None:
      return
    self._sample_key = self._display = None
    self._state.clear_route()
    basemap, self._basemap = self._basemap, CachedBasemap()
    self._retry_at = 0.
    if self._pending is not None and not self._pending.cancel() and not self._pending.done():
      done = self._retiring = Event()

      def release(_):
        basemap.close()
        done.set()

      self._pending.add_done_callback(release)
    else:
      basemap.close()
    self._pending = None
    if self._worker is not None:
      self._worker.shutdown(wait=False, cancel_futures=True)
      self._worker = None
    self._clear_roads()

  def render(self, rect, ui_state, now):
    if rect.width <= 0 or rect.height <= 0:
      return
    self._active = True
    rl.draw_rectangle_rec(rect, rl.Color(*BACKGROUND))
    nav = live_naver(ui_state.sm, now)
    cancelled_ns = self._state.observe_phone(nav)
    if self._subscriptions is None:
      self._subscriptions = _NavigationSubscriptions(ui_state.sm)
    if self._phone.draw(rect, nav.sessionId if nav is not None else "", ui_state.params, now):
      self._deactivate_fallback()
      if not 0 <= now - self._sample_time < SAMPLE_INTERVAL:
        self._subscriptions.update()
        self._sample_time = now
      guide = vehicle_guidance(self._subscriptions, time.monotonic())
      label = "순정 내비 · 휴대폰 지도" if guide is not None else "휴대폰 내비 · 실시간 지도"
      self._draw_header(rect, guide if guide is not None else naver_guidance(nav, now, cancelled_ns), label, False)
      return
    key = (ui_state.started_frame, rect.width, rect.height)
    if key != self._sample_key or not 0 <= now - self._sample_time < SAMPLE_INTERVAL:
      self._subscriptions.update()
      self._display = self._state.sample(self._subscriptions, time.monotonic(), rect.width, rect.height)
      self._sample_key, self._sample_time = key, now
    display = self._display
    roads_visible = self._draw_roads(rect, display, now)

    scale = max(.6, min(1.5, rect.height / 820))
    if display.lines:
      for width, color in ((14, ROUTE_EDGE), (8, ROUTE)):
        paint = rl.Color(*color)
        for x0, y0, x1, y1 in display.lines:
          rl.draw_line_ex(rl.Vector2(rect.x + x0, rect.y + y0), rl.Vector2(rect.x + x1, rect.y + y1),
                          width * scale, paint)
    if display.marker is not None:
      self._draw_marker(rect, display.marker, scale)

    status = "경로 안내" if roads_visible and display.status == "경로선만 표시" else display.status
    self._draw_header(rect, display.guidance, f"{display.source}  ·  {status}", roads_visible)

  def _draw_header(self, rect, guide, label, roads_visible):
    scale = max(.6, min(1.5, rect.height / 820))
    margin = 22 * scale
    pad = 18 * scale
    font = gui_app.font(FontWeight.DISPLAY)
    x, y = rect.x + margin, rect.y + margin
    panel_width = min(rect.width - 2 * margin, 570 * scale)
    if guide is not None:
      rl.draw_rectangle_rounded(rl.Rectangle(x, y, panel_width, 116 * scale), .18, 8, rl.Color(*PANEL))
      headline = "  ".join(part for part in (guide.arrow, guide.distance) if part)
      if headline:
        self._text(headline, x + pad, y + pad, 42 * scale, font)
      self._text(guide.title, x + pad, y + ((66 if headline else 30) * scale), 25 * scale, font, panel_width - 2 * pad)
      y += 128 * scale
    label_width = min(rect.width - 2 * margin, rl.measure_text_ex(font, label, 20 * scale, 0).x + 2 * pad)
    rl.draw_rectangle_rounded(rl.Rectangle(x, y, label_width, 40 * scale), .26, 8, rl.Color(*PANEL))
    self._text(label, x + pad, y + 8 * scale, 20 * scale, font, label_width - 2 * pad, rl.Color(*MUTED))
    if roads_visible:
      self._text("© OpenStreetMap", rect.x + rect.width - 190 * scale, rect.y + rect.height - 35 * scale,
                 14 * scale, font, color=rl.Color(*MUTED))

  def _clear_roads(self):
    self._road_layer = None
    if self._texture is not None:
      rl.unload_texture(self._texture)
      self._texture = None

  def _draw_roads(self, rect, display, now):
    if self._pending is not None and self._pending.done():
      try:
        layer = self._pending.result()
      except Exception:
        # Auxiliary map failures must leave the UI and warning layers usable.
        layer = None
      self._pending = None
      if layer is not None and display.map_pose is not None:
        self._upload_roads(layer)
        self._road_uploaded_at = now
      elif layer is None:
        self._clear_roads()
        self._retry_at = now + 3.0
    if display.map_pose is None:
      self._clear_roads()
      return False

    origin, world_scale = display.map_pose
    visible, close = False, False
    if self._road_layer is not None and self._texture is not None:
      old_origin, old_scale, anchor = self._road_layer
      scale = world_scale * rect.height
      ratio = scale / old_scale
      dx = ((old_origin[0] - origin[0] + .5) % 1. - .5) * scale
      dy = (old_origin[1] - origin[1]) * scale
      close = max(abs(dx), abs(dy)) < 12
      x, y = rect.width * .5 + dx - anchor[0] * ratio, rect.height * .64 + dy - anchor[1] * ratio
      width, height = self._texture.width * ratio, self._texture.height * ratio
      if x <= 0 and y <= 0 and x + width >= rect.width and y + height >= rect.height:
        rl.draw_texture_pro(self._texture, rl.Rectangle(0, 0, self._texture.width, self._texture.height),
                            rl.Rectangle(rect.x + x, rect.y + y, width, height), rl.Vector2(0, 0), 0, rl.WHITE)
        visible = True

    if self._retiring is not None and self._retiring.is_set():
      self._retiring = None
    refresh = not visible or not close or now - self._road_uploaded_at >= 15
    if self._basemap.rasterize is not None and self._pending is None and self._retiring is None and now >= self._retry_at and refresh:
      if self._worker is None:
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="nav_roads", initializer=_lower_tile_worker_priority)
      self._retry_at = now + .5
      self._pending = self._worker.submit(self._basemap.render, origin, world_scale, rect.width / rect.height)
    return visible

  def _upload_roads(self, layer):
    height, width = layer.pixels.shape[:2]
    pixels = rl.ffi.cast("void *", rl.ffi.from_buffer(layer.pixels))
    if self._texture is not None and (width, height) == (self._texture.width, self._texture.height):
      rl.update_texture(self._texture, pixels)
    else:
      self._clear_roads()
      self._texture = rl.load_texture_from_image(rl.Image(pixels, width, height, 1, rl.PIXELFORMAT_UNCOMPRESSED_R8G8B8A8))
      if not rl.is_texture_valid(self._texture):
        self._texture = None
        return
      rl.set_texture_filter(self._texture, rl.TEXTURE_FILTER_BILINEAR)
    self._road_layer = layer.origin, layer.scale, layer.anchor

  @staticmethod
  def _draw_marker(rect, marker, scale):
    x, y, bearing = marker
    x, y = rect.x + x, rect.y + y
    angle = math.radians(bearing)
    forward_x, forward_y = math.sin(angle), -math.cos(angle)

    def offset(forward, right):
      return rl.Vector2(x + (forward_x * forward - forward_y * right) * scale,
                        y + (forward_y * forward + forward_x * right) * scale)

    rl.draw_circle_v(rl.Vector2(x, y), 22 * scale, rl.Color(*PANEL))
    rl.draw_triangle(offset(17, 0), offset(-10, -9), offset(-10, 9), rl.WHITE)

  @staticmethod
  def _text(text, x, y, size, font, max_width=math.inf, color=rl.WHITE):
    if rl.measure_text_ex(font, text, size, 0).x > max_width:
      while text and rl.measure_text_ex(font, text + "…", size, 0).x > max_width:
        text = text[:-1]
      text += "…"
    draw_text_ui_style(text, x, y, size, color, font=font, border_width=0, shadow_offset=0,
                       align="left_top", y_offset=0)
