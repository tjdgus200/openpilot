"""Render the shared Jetson road scene inside a comma UI tile."""
from dataclasses import replace
from itertools import islice
from pathlib import Path
import math
import sys

import pyray as rl

from openpilot.common.pv5_lane_display import pv5_oem_lane_codes
from openpilot.selfdrive.ui.onroad.pv5_driving_view import fresh_sample
from openpilot.selfdrive.ui.onroad.pv5_summary_road import _radar_ok, _road_caption
from openpilot.system.ui.lib.text_draw import draw_text_ui_style

# The existing Cluster entry points import these modules by their script names.
# Keep the import path change local to loading the on-demand road view.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'carrot' / 'cluster'))
try:
  from cluster_config import (
    CLUSTER_CAMERA_VIEW_MODE_DEFAULT, CLUSTER_CAMERA_VIEW_MODE_EGO_BOTTOM, CLUSTER_CAMERA_VIEW_MODE_PARAM,
    CLUSTER_RADAR_DISPLAY_PARAM, CLUSTER_RADAR_INFO_PARAM, CLUSTER_RADAR_SOURCE_COLOR_PARAM, CLUSTER_THEME_PARAM,
    CLUSTER_RADAR_INFO_ALL_SPEED, CLUSTER_RADAR_INFO_ALL_SPEED_DISTANCE, CLUSTER_RADAR_INFO_NONE,
    CLUSTER_RADAR_INFO_VEHICLE_SPEED_DISTANCE, DARK_CLUSTER_THEME, DEFAULT_LANE_WIDTH_M, MUTED, WHITE, current_cluster_theme,
    normalize_cluster_camera_view_mode, normalize_cluster_radar_display_mode, normalize_cluster_radar_info_mode,
    normalize_cluster_radar_source_color_mode,
  )
  from cluster_models import ClusterUiState, DetectedVehicle, LaneMarking
  from cluster_route_replay import (
    car_state_corner_detections, live_track_to_radar_point, model_lead_detections_from_model_v2,
    model_line_points, model_path_points_from_model_v2, road_edge_confidence_from_std, safe_optional_float,
  )
  from cluster_scene import Vec3, VehicleBox, build_cluster_scene
finally:
  sys.path.pop(0)


# Crops of the HUD ego model at its two road camera poses. Placement is
# relative to the projected ground center, in pixels per 1080px of tile height.
EGO_ASSET_DIR = Path(__file__).resolve().parents[2] / 'carrot/cluster/assets/images'
EGO_SPRITES = {
  CLUSTER_CAMERA_VIEW_MODE_DEFAULT: ('pv5_comma_ego_default.png', -142, -202.15, 284, 289),
  CLUSTER_CAMERA_VIEW_MODE_EGO_BOTTOM: ('pv5_comma_ego_bottom.png', -164, -231.39, 328, 376),
}


EMPTY_ROAD = ClusterUiState(
  speed_kph=0., accel_mps2=0., steering=0., speed_limit_kph=None, speed_limit_source=None,
  cruise_kph=None, cruise_display_state='off', gear_text=None, cruise_gap=None, lfa_active=None,
  left_signal=False, right_signal=False, left_blindspot=False, right_blindspot=False,
  lane_change=None, lane_change_phase='', lane_change_progress=0., highlight_lane=None,
  highlight_lane_offset=None, ego_lane_offset=0., road_view_lane_position=0.,
  camera_lane_center_offset_m=None, lane_width_m=DEFAULT_LANE_WIDTH_M, steering_angle_deg=None,
  surround_yaw_deg=0., surround_pitch_deg=0., surround_view_active=False, lanes=(), onroad=True,
)


def _model_geometry(model, codes):
  if model is None:
    return (), (), DEFAULT_LANE_WIDTH_M
  lanes = []
  boundaries = []
  for i, (line, prob) in enumerate(islice(zip(model.laneLines, model.laneLineProbs, strict=False), 4)):
    points = model_line_points(line)
    if len(points) < 2 or not .4 <= prob <= 1.:
      continue
    code = codes[i - 1] if i in (1, 2) else -1
    style = {0: 'dashed', 1: 'solid'}.get(code, 'unknown')
    lanes.append(LaneMarking(i - 1.5, WHITE if code >= 0 else MUTED, style,
                             width=5 if code >= 0 else 3, model_points=points))
    if i in (1, 2):
      boundaries.append(points[0].lateral_m)
  width = max(2.4, min(4.6, boundaries[1] - boundaries[0])) if len(boundaries) == 2 else DEFAULT_LANE_WIDTH_M
  return tuple(lanes), model_path_points_from_model_v2(model), width


def _road_edges(model):
  edges = [((), None, 0.), ((), None, 0.)]
  if model is None:
    return edges
  fields = ('distanceToRoadEdgeLeft', 'distanceToRoadEdgeRight')
  for index, (line, std) in enumerate(islice(zip(model.roadEdges, model.roadEdgeStds, strict=False), 2)):
    if not 0. <= std <= 1.:
      continue
    points = model_line_points(line)
    if len(points) < 2:
      continue
    distance = safe_optional_float(model.meta, fields[index])
    if distance is not None:
      distance = max(0., min(20., distance))
    edges[index] = points, distance, road_edge_confidence_from_std(std)
  return edges


def _radar_inputs(sample, speed_kph):
  leads = []
  radar = sample('radarState', .35)
  if radar is not None:
    radar_ok = _radar_ok(radar.radarErrors)
    for label, lead in (('L1', radar.leadOne), ('L2', radar.leadTwo)):
      if (lead.status and (not lead.radar or radar_ok)
          and 0. < lead.dRel <= 180. and abs(lead.yRel) <= 12.):
        relative_speed = lead.vRel if math.isfinite(lead.vRel) else None
        absolute_speed = lead.vLead * 3.6 if math.isfinite(lead.vLead) else None
        leads.append(DetectedVehicle(label, lead.dRel, -lead.yRel, source='radarState', primary=True,
                                     relative_speed_mps=relative_speed, absolute_speed_kph=absolute_speed,
                                     radar_track_id=lead.radarTrackId if lead.radar else None))

  points = []
  tracks = sample('liveTracks', .2)
  if tracks is not None and _radar_ok(tracks.errors):
    for index, obj in enumerate(islice(tracks.points, 64)):
      if obj.measured and math.isfinite(obj.yRel):
        point = live_track_to_radar_point(obj, index, speed_kph, allow_legacy_corner_ids=True)
        if point is not None:
          points.append(point)
  return tuple(leads), tuple(points)


def _scene_input(ui, now):
  def sample(name, age):
    return fresh_sample(ui.sm, name, ui.started_frame, now, age)

  car = sample('carState', .5)
  valid_car = car is not None and car.canValid and not car.canTimeout
  if valid_car and str(car.gearShifter) == 'reverse':
    return EMPTY_ROAD, ''
  codes = pv5_oem_lane_codes(car, int(now * 1e9)) if valid_car else (-1, -1)
  model = sample('modelV2', .25)
  lanes, path, width = _model_geometry(model, codes)
  (left_edge, left_distance, left_confidence), (right_edge, right_distance, right_confidence) = _road_edges(model)
  speed_kph = car.vEgo * 3.6 if valid_car and math.isfinite(car.vEgo) else 0.
  leads, points = _radar_inputs(sample, speed_kph)
  model_leads = model_lead_detections_from_model_v2(model) if model is not None else ()
  corner_detections = car_state_corner_detections(car) if valid_car else ()
  # Keep the HUD's corner stream precedence. The front stream still supplies
  # lead detections when corner points own the background.
  corner_points = tuple(point for point in points if point.source == 'cornerRadar')
  state = replace(
    EMPTY_ROAD, lanes=lanes, model_path=path, lane_width_m=width,
    speed_kph=speed_kph,
    left_road_edge_points=left_edge, right_road_edge_points=right_edge,
    left_road_edge_offset=left_edge[0].lateral_m / width if left_edge else None,
    right_road_edge_offset=right_edge[0].lateral_m / width if right_edge else None,
    left_road_edge_confidence=left_confidence, right_road_edge_confidence=right_confidence,
    left_road_edge_distance_m=left_distance, right_road_edge_distance_m=right_distance,
    left_signal=valid_car and car.leftBlinker, right_signal=valid_car and car.rightBlinker,
    left_blindspot=valid_car and car.leftBlindspot, right_blindspot=valid_car and car.rightBlindspot,
    detected_vehicles=(*leads, *model_leads, *corner_detections), radar_points=corner_points or points,
  )
  return state, _road_caption(ui, now, car)


def _triangle_points(points):
  result = rl.ffi.new('struct Vector2[]', len(points))
  for index, point in enumerate(points):
    result[index].x, result[index].y = point.x, point.y
  return result


class Pv5HudRoadView:
  """Reuse HUD geometry and classification with cached 2D draws and the UI SubMaster."""
  def __init__(self):
    self._tile = None
    self._sample_time = -math.inf
    self._draw_strips = ()
    self._draw_markers = []
    self._lead_outline = []
    self._labels = []
    self._caption = ''
    self._has_data = False
    self._settings_time = -math.inf
    self._theme = DARK_CLUSTER_THEME
    self._settings = {}
    self._ego_mode = None
    self._ego_texture = None
    self._ego_source = None
    self._ego_dest = None

  def close(self):
    if self._ego_texture is not None:
      rl.unload_texture(self._ego_texture)
    self._ego_texture = self._ego_source = self._ego_dest = self._ego_mode = None

  def _place_ego(self, mode, anchor, tile_height):
    filename, left, top, width, height = EGO_SPRITES[mode]
    if mode != self._ego_mode:
      self.close()
      self._ego_mode = mode
      if rl.is_window_ready():
        texture = rl.load_texture(str(EGO_ASSET_DIR / filename))
        if rl.is_texture_valid(texture):
          self._ego_texture = texture
          self._ego_source = rl.Rectangle(0, 0, texture.width, texture.height)
          rl.set_texture_filter(texture, rl.TextureFilter.TEXTURE_FILTER_BILINEAR)
    if self._ego_texture is None:
      return False
    scale = tile_height / 1080.
    self._ego_dest = rl.Rectangle(anchor.x + left * scale, anchor.y + top * scale, width * scale, height * scale)
    return True

  def _read_settings(self, ui, now):
    if 0 <= now - self._settings_time < 1.:
      return
    self._settings_time = now
    params = getattr(ui, 'params', None)
    get = params.get if params is not None else {}.get
    camera_mode = normalize_cluster_camera_view_mode(get(CLUSTER_CAMERA_VIEW_MODE_PARAM))
    self._theme = current_cluster_theme(get(CLUSTER_THEME_PARAM))
    self._settings = {
      'camera_view_mode': camera_mode if camera_mode == CLUSTER_CAMERA_VIEW_MODE_EGO_BOTTOM else CLUSTER_CAMERA_VIEW_MODE_DEFAULT,
      'radar_display_mode': normalize_cluster_radar_display_mode(get(CLUSTER_RADAR_DISPLAY_PARAM)),
      'radar_info_mode': normalize_cluster_radar_info_mode(get(CLUSTER_RADAR_INFO_PARAM)),
      'radar_source_color_mode': normalize_cluster_radar_source_color_mode(get(CLUSTER_RADAR_SOURCE_COLOR_PARAM)),
    }

  def _sample(self, rect, ui, now):
    self._read_settings(ui, now)
    state, self._caption = _scene_input(ui, now)
    state = replace(state, **self._settings)
    self._has_data = bool(state.lanes or state.model_path or state.detected_vehicles or state.radar_points
                          or state.left_road_edge_points or state.right_road_edge_points)
    self._draw_strips = []
    self._draw_markers.clear()
    self._lead_outline.clear()
    self._labels.clear()
    self._ego_dest = None
    if not self._has_data:
      return
    scene = build_cluster_scene(state, theme=self._theme)
    camera = scene.camera
    cx, cy, cz = _xyz(camera.position)
    dy, dz = camera.target.y - cy, camera.target.z - cz
    norm = math.hypot(dy, dz)
    pitch_y, pitch_z = dy / norm, dz / norm
    focal = rect.height / (2. * math.tan(math.radians(camera.fovy_deg) / 2.))
    center_x, center_y = rect.x + rect.width / 2., rect.y + rect.height / 2.
    shift_x = scene.scene_shift_x_m - cx

    def project(point, offset=0.):
      y, z = point.y - cy, point.z - cz
      scale = focal / max(.1, pitch_y * y + pitch_z * z)
      return rl.Vector2(center_x + (point.x + shift_x + offset) * scale,
                        center_y - (pitch_y * z - pitch_z * y) * scale)

    edges = scene.road_edges if state.left_road_edge_points or state.right_road_edge_points else ()
    path = scene.planned_path if len(state.model_path) >= 2 else ()
    for strip in (*edges, *scene.lane_markings, *path):
      points = [project(point, strip.x_offset_m) for pair in zip(strip.left, strip.right, strict=False) for point in pair]
      if len(points) >= 4:
        self._draw_strips.append((_triangle_points(points), len(points), rl.Color(*strip.color)))

    for obj in sorted((*scene.radar_points, *scene.vehicles), key=lambda item: item.center.y, reverse=True):
      if isinstance(obj, VehicleBox):
        if not obj.source and not obj.label:
          anchor = project(Vec3(obj.center.x, obj.center.y, 0.))
          if self._place_ego(state.camera_view_mode, anchor, rect.height):
            continue
        self._add_vehicle(project, obj)
        p = project(Vec3(obj.center.x, obj.center.y, obj.height_m + .15))
      else:
        p = project(obj.center)
        edge = project(Vec3(obj.center.x + obj.radius_m, obj.center.y, obj.center.z))
        half_size = max(2., abs(edge.x - p.x))
        self._draw_markers.append((rl.Rectangle(p.x - half_size, p.y - half_size, 2 * half_size, 2 * half_size),
                                   rl.Color(*obj.color)))
      self._add_label(obj, p, state.radar_info_mode, ui.is_metric)
    self._layout_labels(rect)

  def _add_label(self, obj, point, mode, metric):
    vehicle = isinstance(obj, VehicleBox)
    selected = vehicle and obj.primary and obj.label == 'L1'
    if (not obj.label or (mode == CLUSTER_RADAR_INFO_NONE and not selected) or
        (not vehicle and mode not in (CLUSTER_RADAR_INFO_ALL_SPEED, CLUSTER_RADAR_INFO_ALL_SPEED_DISTANCE))):
      return
    speed = obj.absolute_speed_kph
    speed_text = ''
    if mode != CLUSTER_RADAR_INFO_NONE and speed is not None and abs(speed) > 8.:
      speed_text = f'{speed if metric else speed * .621371:.0f} {"km/h" if metric else "mph"}'
    distance = obj.longitudinal_m
    show_distance = selected or mode in (CLUSTER_RADAR_INFO_VEHICLE_SPEED_DISTANCE, CLUSTER_RADAR_INFO_ALL_SPEED_DISTANCE)
    distance_text = f'{distance:.0f} m' if show_distance and distance is not None and distance > 0. else ''
    if distance_text or speed_text:
      self._labels.append((not selected, abs(distance or 0.), point, distance_text, speed_text))

  def _layout_labels(self, rect):
    tile_scale = min(rect.width / 940., rect.height / 480.)
    groups = sorted(self._labels, key=lambda label: label[:2])
    self._labels.clear()
    occupied = []
    for secondary, _, point, distance, speed in groups:
      size = (17. if secondary else 22.) * tile_scale
      lines = [(text, size * factor) for text, factor in ((distance, 1.08), (speed, 1.)) if text]
      height = sum(font_size for _, font_size in lines) * 1.15
      width = max(len(text) * font_size * .68 for text, font_size in lines)
      left = point.x - width / 2.
      top = point.y - 5. * tile_scale - height
      if secondary and (left < rect.x or left + width > rect.x + rect.width or top < rect.y
                        or top + height > rect.y + rect.height):
        continue
      left = max(rect.x, min(rect.x + rect.width - width, left))
      top = max(rect.y, min(rect.y + rect.height - height, top))
      right, bottom = left + width, top + height
      if any(left < r and l < right and top < b and t < bottom for l, t, r, b in occupied):
        continue
      occupied.append((left, top, right, bottom))
      for text, font_size in lines:
        self._labels.append((text, left + width / 2., top + font_size / 2., font_size))
        top += font_size * 1.15
      if len(occupied) == 12:
        break

  def _add_vehicle(self, project, vehicle):
    ego = not vehicle.source and not vehicle.label
    width_scale, length_scale, height_scale = (1., 1., 1.) if ego else (.68, .64, .45)
    w = vehicle.width_m * width_scale / 2.
    length = vehicle.length_m * length_scale / 2.
    z = vehicle.height_m * height_scale
    x, y, _ = _xyz(vehicle.center)

    def corner(side, end, height):
      return project(Vec3(x + vehicle.right_x * side + vehicle.forward_x * end,
                          y + vehicle.right_y * side + vehicle.forward_y * end, height))

    def face(a, b, c, d, color):
      cross = (b.x - a.x) * (d.y - a.y) - (b.y - a.y) * (d.x - a.x)
      points = (b, a, c, d) if cross > 0. else (a, b, d, c)
      self._draw_strips.append((_triangle_points(points), 4, rl.Color(*color)))

    base = tuple(corner(side, end, .035) for side, end in ((-w, -length), (w, -length), (w, length), (-w, length)))
    if ego:
      # Opaque, angular body and dark glazing approximating the HUD vehicle
      # mesh, with just screen-projected facets and no texture or 3D context.
      rear_left, rear_right = corner(-w, -length, z * .62), corner(w, -length, z * .62)
      nose_left, nose_right = corner(-w, length, z * .54), corner(w, length, z * .54)
      roof_back_l, roof_back_r = corner(-w * .8, -length * .12, z), corner(w * .8, -length * .12, z)
      roof_front_l, roof_front_r = corner(-w * .8, length * .35, z * .94), corner(w * .8, length * .35, z * .94)
      face(base[0], base[3], nose_left, rear_left, (94, 101, 110, 255))
      face(base[1], base[2], nose_right, rear_right, (94, 101, 110, 255))
      face(rear_left, nose_left, roof_front_l, roof_back_l, (64, 72, 81, 255))
      face(rear_right, nose_right, roof_front_r, roof_back_r, (64, 72, 81, 255))
      face(roof_front_l, roof_front_r, nose_right, nose_left, (74, 90, 103, 255))
      face(roof_back_l, roof_back_r, roof_front_r, roof_front_l, (132, 142, 153, 255))
      face(rear_left, rear_right, roof_back_r, roof_back_l, (107, 117, 126, 255))
      face(base[0], base[1], rear_right, rear_left, (52, 60, 69, 255))
      return
    top = tuple(corner(side, end, z + .035) for side, end in ((-w, -length), (w, -length), (w, length), (-w, length)))
    face(base[0], base[3], top[3], top[0], vehicle.side_color)
    face(base[1], base[2], top[2], top[1], vehicle.side_color)
    face(top[0], top[1], top[2], top[3], vehicle.top_highlight)
    face(base[0], base[1], top[1], top[0], vehicle.rear_color)
    if vehicle.primary and vehicle.label == 'L1':
      halo_w, halo_l = w + .12, length + .16
      halo = tuple(corner(side, end, z + .10) for side, end in
                   ((-halo_w, -halo_l), (halo_w, -halo_l), (halo_w, halo_l), (-halo_w, halo_l)))
      self._lead_outline.extend(zip(halo, (*halo[1:], halo[0]), strict=True))

  def render(self, rect, ui, now):
    if rect.width <= 0 or rect.height <= 0:
      return
    key = (ui.started_frame, rect.x, rect.y, rect.width, rect.height)
    if self._tile != key or not 0 <= now - self._sample_time < .125:
      self._sample(rect, ui, now)
      self._tile, self._sample_time = key, now
    rl.draw_rectangle_rec(rect, rl.Color(*self._theme.bg, 255))
    for points, count, color in self._draw_strips:
      rl.rl.DrawTriangleStrip(points, count, color)
    for box, color in self._draw_markers:
      rl.draw_rectangle_rec(box, color)
    scale = min(rect.width / 940., rect.height / 480.)
    for a, b in self._lead_outline:
      rl.draw_line_ex(a, b, max(1., 1.5 * scale), rl.WHITE)
    if self._ego_dest is not None:
      rl.draw_texture_pro(self._ego_texture, self._ego_source, self._ego_dest, rl.Vector2(0, 0), 0., rl.WHITE)
    text_color = rl.Color(*self._theme.text, 255)
    for text, x, y, font_size in self._labels:
      draw_text_ui_style(text, x, y, font_size, text_color, align='center', y_offset=0)
    if not self._has_data:
      draw_text_ui_style('표시할 차선·물체 없음', rect.x + rect.width / 2, rect.y + rect.height / 2,
                         25 * scale, rl.LIGHTGRAY, align='center', y_offset=0, border_width=0, shadow_offset=0)
    if self._caption:
      draw_text_ui_style(self._caption, rect.x + 18 * scale, rect.y + 12 * scale, 30 * scale, text_color,
                         align='left_top', y_offset=0, border_width=0, shadow_offset=0)


def _xyz(point):
  return point.x, point.y, point.z
