"""PV5 external HUD projection and mesh drawing.

Adapted from cluster_ar_draw.py and cluster_map.py (leehyuk1108/carrotpilot,
WIP-FR c58a322c7efd4be3c740fb752946374ec5dfe49b). Copyright (c) 2018,
Comma.ai, Inc. MIT license in the host bundle's LICENSE.
"""
from __future__ import annotations

from functools import lru_cache
from typing import NamedTuple
import math

import numpy as np
import pyray as rl

import hud_ar_filter as AR
from hud_ar_filter import S, X, ArRoad, smoothstep
from hud_ar_road import View

W, H = 1920., 480.
BG = (6, 9, 15)
GREEN, ICE = (48, 209, 140), (190, 215, 240)
AMBER, ORANGE, RED, WHITE = (255, 166, 38), (255, 150, 30), (255, 64, 58), (255, 255, 255)
SIDE = (184, 192, 201)
MAX_VERTICES = 30000
TURN_FROM_M = 120.0      # the arrows at a turn
MAP_CX, MAP_CY = 1650.0, 340.0     # the car on the map
MAP_EYE_M = 170.0                  # the map is seen from this far behind the car
MAP_ROUTE = (92, 170, 255)


def mix(a, b, t: float) -> tuple[int, int, int]:
  t = max(0.0, min(1.0, t))
  return tuple(int(p + (q - p) * t) for p, q in zip(a[:3], b[:3], strict=True))


def rgba(color, alpha) -> np.ndarray:
  """alpha of any shape -> ... x 4, 0-255."""
  alpha = np.asarray(alpha, float)
  out = np.empty((*alpha.shape, 4))
  out[..., :3] = color[:3]
  out[..., 3] = np.clip(alpha, 0.0, 1.0) * 255.0
  return out


@lru_cache(maxsize=256)
def corners(rows: int, cols: int, count: int = 1) -> np.ndarray:
  """The two triangles of every field of a grid of points, or of several grids one after the other."""
  at = np.arange(count * rows * cols).reshape(count, rows, cols)
  p00, p01, p10, p11 = at[:, :-1, :-1], at[:, :-1, 1:], at[:, 1:, :-1], at[:, 1:, 1:]
  return np.stack([p00, p01, p11, p00, p11, p10], axis=-1).reshape(-1)


class Canvas:
  """Collects coloured surfaces and hands them to the GPU at once: thousands of single rlgl calls from Python would take
  longer than the frame."""

  def __init__(self) -> None:
    self.points: list[np.ndarray] = []
    self.colors: list[np.ndarray] = []
    self.mesh = None
    self.material = None

  def add(self, triangles: tuple[np.ndarray, np.ndarray]) -> None:
    self.points.append(triangles[0])
    self.colors.append(triangles[1])

  def grid(self, points: np.ndarray, colors: np.ndarray) -> None:
    """(L x) R x C points and their colours, a surface between neighbours."""
    *count, r, c = points.shape[:-1]
    if r < 2 or c < 2 or colors[..., 3].max() < 0.5:
      return
    index = corners(r, c, math.prod(count))
    self.points.append(points.reshape(-1, 2)[index])
    self.colors.append(colors.reshape(-1, 4)[index])

  def stroke(self, points: np.ndarray, width, colors: np.ndarray, glow=0.0, glow_alpha=0.38, feather: float = 1.0) -> None:
    """A line (or L x n x 2: several) of its own width at each point, with soft edges and, if asked, light around it.
    glow_alpha: one, or L of them."""
    n = points.shape[-2]
    if n < 2:
      return
    d = np.empty_like(points)
    d[..., 1:-1, :] = points[..., 2:, :] - points[..., :-2, :]
    d[..., 0, :], d[..., -1, :] = points[..., 1, :] - points[..., 0, :], points[..., -1, :] - points[..., -2, :]
    size = np.maximum(np.hypot(d[..., 0], d[..., 1]), 1e-6)
    half, glow = np.asarray(width, float) * 0.5, np.asarray(glow, float)
    lit = bool(glow.any())
    off = np.empty((*points.shape[:-1], 6 if lit else 4))
    off[..., -2 if lit else -1], off[..., -3 if lit else -2] = half + feather, half
    if lit:
      off[..., -1] = half + feather + glow
    k = off.shape[-1] // 2
    off[..., :k] = -off[..., :k - 1:-1]
    ramp = np.zeros((*np.shape(glow_alpha), 2 * k))
    ramp[..., k - 1:k + 1] = 1.0
    if lit:
      ramp[..., 1] = ramp[..., 4] = glow_alpha
    p = np.empty((*off.shape, 2))
    p[..., 0] = points[..., 0, None] - (d[..., 1] / size)[..., None] * off
    p[..., 1] = points[..., 1, None] + (d[..., 0] / size)[..., None] * off
    c = np.empty((*off.shape, 4))
    c[...] = colors[..., None, :]
    c[..., 3] *= ramp[..., None, :] if ramp.ndim > 1 else ramp
    self.grid(p, c)

  def draw(self) -> None:
    if not self.points:
      return
    points, colors = np.concatenate(self.points), np.concatenate(self.colors)
    self.points, self.colors = [], []
    if self.mesh is None:
      self._make()
    rl.rl_draw_render_batch_active()      # what was drawn before stays below
    for first in range(0, len(points), MAX_VERTICES):
      self._draw(points[first:first + MAX_VERTICES], colors[first:first + MAX_VERTICES].astype(np.uint8))

  def _draw(self, points: np.ndarray, paint: np.ndarray) -> None:
    n = len(points)
    xyz = np.zeros((n, 3), np.float32)
    # Raylib applies the same active design-to-display matrix as the video.
    xyz[:, :2] = points
    ffi = rl.ffi
    rl.update_mesh_buffer(self.mesh, 0, ffi.cast("void *", xyz.ctypes.data), xyz.nbytes, 0)
    rl.update_mesh_buffer(self.mesh, 3, ffi.cast("void *", paint.ctypes.data), paint.nbytes, 0)
    self.mesh.vertexCount, self.mesh.triangleCount = n, n // 3
    rl.rl_disable_backface_culling()
    try:
      rl.draw_mesh(self.mesh, self.material, rl.matrix_identity())
    finally:
      rl.rl_enable_backface_culling()

  def _make(self) -> None:
    mesh = rl.Mesh()
    mesh.vertexCount, mesh.triangleCount = MAX_VERTICES, MAX_VERTICES // 3
    ffi = rl.ffi
    mesh.vertices = ffi.cast("float *", rl.mem_alloc(MAX_VERTICES * 12))
    mesh.colors = ffi.cast("unsigned char *", rl.mem_alloc(MAX_VERTICES * 4))
    if mesh.vertices == ffi.NULL or mesh.colors == ffi.NULL:
      rl.mem_free(mesh.vertices)
      rl.mem_free(mesh.colors)
      raise MemoryError("AR mesh allocation failed")
    held = ffi.new("Mesh *", mesh)
    rl.upload_mesh(held, True)
    self.mesh = held[0]
    self.material = rl.load_material_default()
    self._held = held

  def close(self) -> None:
    if self.mesh is not None:
      rl.unload_mesh(self.mesh)
      if self.material is not None:
        rl.unload_material(self.material)
      self.mesh = self.material = None


def behind(road: ArRoad, x, y):
  """0 where the car ahead covers the road: beyond it, and seen past neither of its sides."""
  if road.lead is None:
    return 1.0
  d, side = road.lead
  beside = np.abs(y / x - side / d) * d
  return 1.0 - road.lead_alpha * smoothstep((x - d + 0.3) / 0.8) * smoothstep((1.35 - beside) / 0.35)


OWN = np.array([False, True, True, False])           # of the model's four lines, those of the car's lane
LINES_FAR = 1.0 - smoothstep((X - 28.0) / 45.0)


def lane_lines(c: Canvas, view: View, road: ArRoad, tint=None, dim=(1.0, 1.0, 1.0, 1.0)) -> None:
  p = smoothstep((np.asarray(road.probs) - 0.18) / 0.35) * dim
  shown = np.flatnonzero(p > 0.02)
  if not len(shown):
    return
  own, y, metre = OWN[shown][:, None], road.lanes[shown], view.metre(X)
  alpha = p[shown][:, None] * np.where(own, 0.92, 0.42) * LINES_FAR * behind(road, X, y)
  width = np.minimum(np.maximum(metre * np.where(own, 0.10, 0.06), 1.1), np.where(own, 5.0, 3.0))
  c.stroke(view.points(X, y, road.z), width, rgba(tint or WHITE, alpha), glow=np.minimum(width * 2.2, 11.0) * own, glow_alpha=0.20 * own[:, 0])


PATH_CROSS, PATH_ALPHA = np.array([-0.95, -0.55, -0.2, 0.2, 0.55, 0.95]), np.array([0.40, 0.17, 0.09, 0.09, 0.17, 0.40])


def path_band(c: Canvas, view: View, road: ArRoad, near, far, k: float = 1.0, end: float | None = None) -> None:
  """Where the car is about to go: the model's path, as far as the model says, with the shape it has in a turn."""
  stop = float(min(60.0, end if end is not None else road.length))
  if road.lead is not None and end is None:
    away, at = AR.nearest(road.way, *road.lead)
    stop += (min(stop, at - 0.5) - stop) * road.lead_alpha * float(smoothstep((1.9 - away) / 0.6))
  if stop < 7.0:
    return
  s = np.linspace(2.2, math.sqrt(stop), 34) ** 2
  x, y = np.interp(s, S, road.way[:, 0]), np.interp(s, S, road.way[:, 1])
  z = np.interp(x, X, road.z)
  f = k * smoothstep((s - 5.0) / 3.5) * (1.0 - smoothstep((s - stop * 0.4) / (stop * 0.6))) * np.cumprod(x > 3.0)
  forth, right = np.gradient(x), np.gradient(y)
  size = np.maximum(np.hypot(forth, right), 1e-6)
  out_x, out_y = -right / size, forth / size        # a metre to the right of it
  near, far = np.asarray(near, float), np.asarray(far, float)
  mixed = np.floor(near + (far - near) * smoothstep((s - 6.0) / max(1.0, stop - 6.0))[:, None])
  colors = np.empty((len(s), 6, 4))
  colors[..., :3], colors[..., 3] = mixed[:, None], PATH_ALPHA * f[:, None] * 255.0
  points = view.points(x[:, None] + out_x[:, None] * PATH_CROSS, y[:, None] + out_y[:, None] * PATH_CROSS, z[:, None])
  c.grid(points, colors)
  bright = np.concatenate([mixed + (255.0 - mixed) * 0.42, (f * 255.0)[:, None]], axis=1)
  metre = view.metre(x)
  c.stroke(points[:, (0, -1)].swapaxes(0, 1), np.minimum(np.maximum(metre * 0.05, 1.0), 3.4), bright,
           glow=9.0 * np.minimum(np.maximum(metre / 90.0, 0.2), 1.0))


def blind_side(c: Canvas, view: View, road: ArRoad, side: int, color, alpha: float, danger: float, pulse: float) -> None:
  """The lane beside: its floor in colour from the line outwards and, when the car wants there, a wall on the line."""
  line = road.right if side > 0 else road.left
  x = np.linspace(math.sqrt(4.6), math.sqrt(38.0), 34) ** 2
  y, z = np.interp(x, X, line), np.interp(x, X, road.z)
  t, a = np.array([0.0, 0.12, 0.35, 0.7, 1.0]), np.array([1.0, 0.70, 0.40, 0.16, 0.0])
  f = 1.0 - smoothstep((x - 8.0) / 28.0)
  strong = alpha * (0.72 - (0.22 - 0.16 * pulse) * danger)
  across = y[:, None] + side * 3.3 * t[None, :]
  c.grid(view.points(x[:, None], across, z[:, None]), rgba(color, strong * a[None, :] * f[:, None]))
  hidden = behind(road, x, y)
  if danger > 0.0:
    up, w = np.array([0.0, 0.10, 0.35, 0.7, 1.0]), np.array([1.0, 0.55, 0.26, 0.08, 0.0])
    c.grid(view.points(x[:, None], y[:, None], z[:, None] - 0.95 * up[None, :]),
           rgba(color, danger * alpha * (0.42 + 0.22 * pulse) * w[None, :] * (f * hidden)[:, None]))
  c.stroke(view.points(x, y, z), np.clip(view.metre(x) * (0.13 + 0.03 * danger), 1.2, 7.0), rgba(mix(color, WHITE, 0.10), alpha * f * hidden),
           glow=np.clip(view.metre(x) * 0.3, 2.0, 16.0))


def lead_mark(c: Canvas, view: View, road: ArRoad, color, hot: float, pulse: float, alpha: float = 1.0) -> tuple[float, float] | None:
  """A bow under the car ahead. The return is where its distance goes."""
  if road.lead is None:
    return None
  d, side = road.lead
  z = float(np.interp(d, X, road.z))
  (x0, y0), (x1, y1) = view.points([d, d], [side - 0.95, side + 0.95], z)
  w = max(40.0, (x1 - x0)) * (1.0 + 0.10 * hot)
  cx, cy = (x0 + x1) * 0.5, (y0 + y1) * 0.5
  if hot > 0.02:
    cy = min(cy, 436.0)
  t = np.linspace(0.0, 1.0, 29)
  bow, e = min(20.0, w * 0.07), min(8.0, max(3.2, w * 0.027)) * (1.0 + 0.6 * hot)
  points = np.stack([cx - w * 0.5 + w * t, cy + (1.0 - (2.0 * t - 1.0) ** 2) * bow], axis=1)
  a = alpha * road.lead_alpha * smoothstep(np.minimum(t, 1.0 - t) / 0.14)
  if hot > 0.02:   # its light on the car
    up = np.linspace(0.0, 1.0, 5)
    rise = (26.0 + 26.0 * pulse) * hot + w * 0.10 * hot
    c.grid(points[None, :, :] - np.stack([np.zeros_like(up), up * rise], axis=1)[:, None, :],
           rgba(color, 0.42 * hot * a[None, :] * ((1.0 - up) ** 1.6)[:, None]))
  c.stroke(points, e, rgba(color, 0.96 * a), glow=e * 2.6 + 10.0 * hot, glow_alpha=0.30)
  return cx, cy + bow + e * 0.5


def stop_line(c: Canvas, view: View, road: ArRoad, x: float, alpha: float) -> tuple[float, float]:
  """Where the car stops for a red light: a line across the lane with light standing on it. The return is for its distance."""
  left, right, z = (float(np.interp(x, X, v)) for v in (road.left, road.right, road.z))
  t = np.linspace(0.0, 1.0, 20)
  y = left + 0.1 + (right - left - 0.2) * t
  a = alpha * smoothstep(np.minimum(t, 1.0 - t) * 19.0 / 2.5)
  up, w = np.array([0.0, 0.25, 0.95]), np.array([0.75, 0.36, 0.0])
  c.grid(view.points(x, y[:, None], z - up[None, :]), rgba(RED, a[:, None] * w[None, :]))
  dx, w = np.array([-0.32, -0.24, 0.24, 0.32]), np.array([0.0, 1.0, 1.0, 0.0])
  c.grid(view.points(x + dx[None, :], y[:, None], z), rgba(mix(RED, WHITE, 0.18), a[:, None] * w[None, :]))
  at = view.points(x - 0.2, (left + right) * 0.5, z)
  return float(at[0]), float(at[1])


@lru_cache(maxsize=2)
def shade(background, picture) -> tuple[np.ndarray, np.ndarray]:
  """Finish the scene with opaque side gradients and a soft navigation scrim."""
  c = Canvas()
  # Both supported sensors fill the height. Draw the side panels last in
  # the same mesh to mask any lane or path vertices projected off-camera.
  left, _, width, _ = picture
  t = np.linspace(0., 1., 12)
  rows = np.array([0., .42, .68, 1.])
  outer = np.asarray((8, 15, 27))
  inner = np.asarray(((17, 30, 49), (26, 50, 76), (20, 39, 59), (14, 27, 43)))
  paint = np.full((len(rows), len(t), 4), 255.)
  paint[:, :, :3] = outer + (inner[:, None, :] - outer) * t[None, :, None] ** 1.6
  for edge, border in ((0., left), (W, left + width)):
    if abs(edge - border) > 1e-6:
      x = edge + (border - edge) * t
      c.grid(np.stack(np.meshgrid(x, rows * H), axis=2), paint)
  t = np.linspace(0.0, 1.0, 9)
  c.grid(np.stack(np.meshgrid([0.0, W], t * 150.0), axis=2), rgba(background, np.stack([0.56 * (1.0 - t) ** 1.6] * 2, axis=1)))
  c.grid(np.stack(np.meshgrid([0.0, W], H - t * 84.0), axis=2), rgba(background, np.stack([0.5 * (1.0 - t) ** 1.3] * 2, axis=1)))
  return np.concatenate(c.points), np.concatenate(c.colors)


def turn_arrows(c: Canvas, view: View, road: ArRoad, distance: float, right: bool, phase: float, alpha: float) -> None:
  """Three arrow heads over the road where it turns off, running that way."""
  x = max(12.0, distance)
  ahead = view.points(x, np.interp(x, X, road.path), np.interp(x, X, road.z))
  h = max(46.0, min(120.0, float(view.metre(x)) * 2.6))
  q = 1.0 if right else -1.0
  cx, cy = float(ahead[0]), float(ahead[1]) - h * 0.95
  h *= 0.82
  w, gap = h * 0.17, h * 0.40
  cx += q * h * 0.2
  if road.lead is not None and road.lead[0] < x + 4.0:   # beside the car ahead
    d, side = road.lead
    edge = view.points(d, side + q * 1.15, float(np.interp(d, X, road.z)))
    k = road.lead_alpha
    cx += (float(edge[0]) + q * 16.0 - cx) * k
    cy += (float(edge[1]) - float(view.metre(d)) * 0.95 - cy) * k
  across, ramp = np.array([-1.5, 0.0, w, w + 1.5]), np.array([0.0, 1.0, 1.0, 0.0])
  for i in range(3):
    lit = 0.38 + 0.57 * float(smoothstep(1.0 - abs(((phase - i * 0.2) % 1.0) - 0.4) / 0.4))
    x0 = cx + q * gap * i
    tips = np.array([[x0, cy - h * 0.5], [x0 + q * h * 0.34, cy], [x0, cy + h * 0.5]])
    points = tips[:, None, :] + np.stack([across * q, np.zeros(4)], axis=1)[None, :, :]
    c.grid(points, rgba((120, 190, 255), np.stack([ramp * lit * alpha] * 3)))


def on_map(ahead: np.ndarray, right: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
  """Panel points of places on the leaning map, how large things are there (1 at the car) and how much of them is seen."""
  size = MAP_EYE_M / np.maximum(MAP_EYE_M + ahead, 20.0)
  x, y = MAP_CX + right * size * 1.35, MAP_CY - (1.0 - size) * 345.0
  seen = ((1.0 - smoothstep((ahead - 230.0) / 260.0)) * smoothstep((y - 78.0) / 40.0) * smoothstep((ahead + 34.0) / 30.0)
          * (1.0 - smoothstep((np.abs(x - MAP_CX) - 130.0) / 115.0)))
  return np.stack([x, y], axis=1), size, seen


ROUND = np.hanning(9)[1:-1] / np.hanning(9).sum()     # over 21 m of a corner


def route_ahead(car: RouteFrame, route: np.ndarray, end_m: float = 620.0, off_m: float = 40.0) -> np.ndarray | None:
  """(ahead, right) every 3 m from the car on along its route, its corners round; None when the car is not on it."""
  if len(route) < 2:
    return None
  points = np.stack(car.flat(route), axis=1)
  a, step = points[:-1], np.diff(points, axis=0)
  long2 = np.maximum((step ** 2).sum(axis=1), 1e-9)
  share = np.clip(-(a * step).sum(axis=1) / long2, 0.0, 1.0)
  away = np.hypot(*(a + share[:, None] * step).T)
  away = away + 25.0 * (step[:, 0] < 0.0)        # rather the part that goes the car's way, where the route comes back beside itself
  i = int(np.argmin(away))
  if np.hypot(*(a[i] + share[i] * step[i])) > off_m:
    return None
  # Onto it at a flat angle: the next point may be half a kilometre on.
  size = math.sqrt(long2[i])
  onto = share[i] + max(12.0, 4.0 * float(np.hypot(*(a[i] + share[i] * step[i])))) / size
  rest = np.concatenate([[[0.0, 0.0]], [a[i] + onto * step[i]] if onto < 1.0 else np.empty((0, 2)), points[i + 1:]])
  along = np.concatenate([[0.0], np.cumsum(np.hypot(*np.diff(rest, axis=0).T))])
  if along[-1] < 3.0:
    return None
  at = np.arange(0.0, min(along[-1], end_m), 3.0)
  line = np.stack([np.interp(at, along, rest[:, 0]), np.interp(at, along, rest[:, 1])], axis=1)
  wide = np.concatenate([line[:1].repeat(3, axis=0), line, line[-1:].repeat(3, axis=0)])
  return np.stack([np.convolve(wide[:, k], ROUND, "valid") for k in (0, 1)], axis=1)


def map_route(c: Canvas, car: RouteFrame, route: np.ndarray) -> bool:
  line = route_ahead(car, route)
  if line is None:
    return False
  points, size, seen = on_map(line[:, 0], line[:, 1])
  if (last := int(np.count_nonzero(np.cumsum(seen <= 0.0) == 0))) >= 2:
    size = np.clip(size, 0.3, 2.0)[:last]
    c.stroke(points[:last], 11.0 * size, rgba(MAP_ROUTE, seen[:last]), glow=9.0 * size, glow_alpha=0.28)
    return True
  return False


@lru_cache(maxsize=1)
def map_car() -> tuple[np.ndarray, np.ndarray]:
  c = Canvas()
  tip, right, notch, left = np.array([[0.0, -15.0], [11.0, 12.0], [0.0, 6.0], [-11.0, 12.0]]) * 1.35 * (1.0, 0.72) + (MAP_CX, MAP_CY)
  c.grid(np.array([[tip, right], [left, notch]]), np.full((2, 2, 4), 255.0))
  for a, b in ((tip, right), (right, notch), (notch, left), (left, tip)):     # its soft edge
    way = (b - a) / np.hypot(*(b - a))
    out = np.array([way[1], -way[0]]) * 1.2
    c.grid(np.array([[a, b], [a + out, b + out]]), np.array([[[255.0] * 4] * 2, [[255.0, 255.0, 255.0, 0.0]] * 2]))
  return np.concatenate(c.points), np.concatenate(c.colors)




class RouteFrame:
  """PV5 route points are (latitude, longitude) in degrees, heading clockwise from north."""

  def __init__(self, fix):
    self.lat, self.lon = fix.latitude, fix.longitude
    bearing = math.radians(fix.heading_deg)
    self.s, self.c = math.sin(bearing), math.cos(bearing)

  def flat(self, route):
    north = (route[:, 0] - self.lat) * 111195.
    east = ((route[:, 1] - self.lon + 180) % 360 - 180) * (111195. * math.cos(math.radians(self.lat)))
    return north * self.c + east * self.s, east * self.c - north * self.s


def draw_route(canvas, navi):
  """Use only the geometry from the active, fresh PV5 navigation session."""
  fix, route = navi.vehicle, navi.route
  if (fix is None or fix.virtual_gps or route is None or not 2 <= len(route.polyline) <= 4096
      or not -90 <= fix.latitude <= 90 or not -180 <= fix.longitude <= 180 or not 0 <= fix.heading_deg <= 360
      or not (fix.latitude or fix.longitude)):
    return False
  points = np.asarray(route.polyline, float)
  if points.shape != (len(route.polyline), 2) or not (np.abs(points) <= (90., 180.)).all():
    return False
  if map_route(canvas, RouteFrame(fix), points):
    canvas.add(map_car())
    return True
  return False


class RoadMark(NamedTuple):
  x: float
  y: float
  distance: float
  tone: tuple[int, int, int]
  kind: str
  speed_kph: float | None = None
  half_width: float = 0.


def _traffic_marks(view: View, road: ArRoad) -> list[RoadMark]:
  """Project rear contact points in one batch, using the same road surface as the lead."""
  if not road.traffic:
    return []
  forward = np.asarray([v.x for v in road.traffic])
  across = np.asarray([v.y for v in road.traffic])
  ground = np.interp(forward, X, road.z)
  a, b, c = view.rows[2]
  depth = a * forward + b * across + c * ground
  points = view.points(forward, across, ground)
  radii = np.clip(view.metre(forward) * .88, 8., 48.)
  left, top, width, height = view.picture()
  marks = []
  for vehicle, (x, y), z, radius in zip(road.traffic, points, depth, radii, strict=True):
    if z > .5 and left < x < left + width and top < y < top + height:
      tone = ORANGE if vehicle.cutin else SIDE
      marks.append(RoadMark(float(x), float(y), vehicle.distance_m, tone,
                            'cutin' if vehicle.cutin else 'side', vehicle.speed_kph, float(radius)))
  return marks


def draw_scene(canvas, lens, road, state, turn, now):
  """As in WIP-FR's _ar_scene; vehicle alerts remain the existing PV5 final layer."""
  marks = []
  if road is not None:
    light = AR.alert_light(state.alert)
    close, crash, driver = float(road.close), float(light == 'red'), float(light == 'orange')
    pulse = .5 + .5 * math.sin(now * 2.0 * math.pi * 1.5)
    base = GREEN if state.cruise_display_state == 'engaged' else ICE
    stop, hot = road.stop_alpha, max(close, crash)
    near = mix(base, RED, crash)
    far = mix(mix(base, RED if stop > close else AMBER, max(close, stop)), RED, crash)
    for q, active, signal in ((-1, state.left_blindspot, state.left_signal), (1, state.right_blindspot, state.right_signal)):
      if active and road.probs[1 if q < 0 else 2] > .4:
        blind_side(canvas, lens, road, q, RED if signal else ORANGE, 1., float(signal), pulse)
    lane_lines(canvas, lens, road, dim=(1., float(not state.left_blindspot), float(not state.right_blindspot), 1.))
    gap = 1.
    if road.lead is not None:
      gap -= (1. - float(smoothstep((road.lead[0] - 11.) / 6.))) * road.lead_alpha
    path_band(canvas, lens, road, near, far, (1. + .3 * hot) * (1. - .4 * driver) * gap,
              end=road.stop + AR.BUMPER_M - .6 if stop > 0. else None)
    if stop > 0.:
      x = road.stop + AR.BUMPER_M
      alpha = stop * float(smoothstep((x - 3.5) / 1.5))
      if alpha > .2:
        at = stop_line(canvas, lens, road, x, alpha)
        marks.append(RoadMark(at[0], at[1] + 7., road.stop, (255, 110, 100), 'stop'))
    beyond = 1. - stop if road.lead is not None and road.lead[0] > road.stop + AR.BUMPER_M else 1.
    tone = ORANGE if road.lead_cutin else mix(WHITE, AMBER, close)
    tone = mix(tone, RED, crash)
    under = lead_mark(canvas, lens, road, tone, hot, pulse, beyond)
    if under is not None and road.lead_alpha * beyond > .2:
      marks.append(RoadMark(*under, road.lead_m, tone, 'lead', road.lead_kph))
    if not crash:
      marks.extend(_traffic_marks(lens, road))
    if turn is not None and 0 < turn[0] < TURN_FROM_M and road.length > 3.5 and not crash:
      turn_arrows(canvas, lens, road, turn[0], turn[1], now * .83 % 1., float(smoothstep((TURN_FROM_M - turn[0]) / 15.)))
  canvas.add(shade(BG, lens.picture()))
  canvas.draw()
  return marks
