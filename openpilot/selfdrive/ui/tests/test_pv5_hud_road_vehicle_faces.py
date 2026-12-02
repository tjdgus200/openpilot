from dataclasses import replace
from types import SimpleNamespace

import pyray as rl
import pytest

from openpilot.selfdrive.ui.onroad import pv5_hud_road as hud


def _cross(a, b, c):
  return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def _hull_area(points):
  points = sorted(set(points))
  def half_hull(ordered):
    half = []
    for point in ordered:
      while len(half) >= 2 and _cross(half[-2], half[-1], point) <= 0.:
        half.pop()
      half.append(point)
    return half[:-1]

  hull = half_hull(points) + half_hull(reversed(points))
  return sum(_cross(hull[0], a, b) for a, b in zip(hull[1:], hull[2:], strict=False)) / 2.


@pytest.mark.parametrize('mode', [hud.CLUSTER_CAMERA_VIEW_MODE_DEFAULT, hud.CLUSTER_CAMERA_VIEW_MODE_EGO_BOTTOM])
@pytest.mark.parametrize('tile', [(0, 0, 2160, 1080), (1080, 0, 1080, 1080)])
@pytest.mark.parametrize('lateral_m', [-3.6, 3.6])
@pytest.mark.parametrize('speed_kph', [-35., 35.])
def test_vehicle_box_draws_camera_facing_end_without_holes(monkeypatch, mode, tile, lateral_m, speed_kph):
  track = SimpleNamespace(trackId=42, dRel=22., yRel=-lateral_m, vLead=speed_kph / 3.6,
                          radarSource='frontRadar', measured=True)
  point = hud.live_track_to_radar_point(track, 0, 0.)
  assert point is not None
  state = replace(hud.EMPTY_ROAD, radar_points=(point,))
  monkeypatch.setattr(hud, '_scene_input', lambda *_: (state, '', None))
  view = hud.Pv5HudRoadView()
  original = view._add_vehicle
  observed = []

  def record(project, vehicle):
    start = len(view._draw_strips)
    bounds = original(project, vehicle)
    if vehicle.label == point.label:
      observed.append((project, vehicle, view._draw_strips[start:], bounds))
    return bounds

  monkeypatch.setattr(view, '_add_vehicle', record)
  params = SimpleNamespace(get={'ClusterHudCameraViewMode': mode}.get)
  rect = rl.Rectangle(*tile)
  view._sample(rect, SimpleNamespace(params=params, is_metric=True), 10.)
  (project, vehicle, strips, bounds), = observed
  expected_end = vehicle.body_color if speed_kph < 0. else vehicle.rear_color
  assert [tuple(getattr(color, name) for name in 'rgba') for _, _, color in strips] == [
    vehicle.side_color, expected_end, vehicle.top_highlight,
  ]
  assert (vehicle.forward_y < 0.) == (speed_kph < 0.)
  if speed_kph < 0.:
    assert vehicle.body_color[0] > 2 * vehicle.body_color[1]

  # Triangle strip order must draw both triangles with the same counterclockwise
  # winding. The three visible quads must fill the projected 3D box silhouette.
  def coords(point):
    return point.x, point.y

  drawn_area = 0.
  for points, count, _ in strips:
    assert count == 4
    a, b, c, d = map(coords, (points[0], points[1], points[2], points[3]))
    first, second = _cross(a, b, c), _cross(c, b, d)
    assert first < 0. and second < 0.
    drawn_area -= (first + second) / 2.

  w, length, height = vehicle.width_m * .68 / 2., vehicle.length_m * .64 / 2., vehicle.height_m * .45
  corners = [coords(project(hud.Vec3(vehicle.center.x + vehicle.right_x * side + vehicle.forward_x * end,
                                    vehicle.center.y + vehicle.right_y * side + vehicle.forward_y * end, z)))
             for side in (-w, w) for end in (-length, length) for z in (.035, height + .035)]
  assert all(rect.x < x < rect.x + rect.width and rect.y < y < rect.y + rect.height for x, y in corners)
  assert drawn_area == pytest.approx(_hull_area(corners))
  assert bounds.x == pytest.approx(min(x for x, _ in corners))
  assert bounds.y == pytest.approx(min(y for _, y in corners))
  assert bounds.x + bounds.width == pytest.approx(max(x for x, _ in corners))
  assert bounds.y + bounds.height == pytest.approx(max(y for _, y in corners))
