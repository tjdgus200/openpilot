"""Render the shared Jetson road scene inside a comma UI tile."""
from dataclasses import replace
from itertools import islice
from pathlib import Path
import math
import sys

import pyray as rl

from openpilot.common.pv5_bsd_display import EARLY_MAX_AGE_NS, remaining_ns as bsd_remaining_ns
from openpilot.common.pv5_hud_lane_traffic import HudLaneTrafficCache, project_hud_lane_traffic
from openpilot.common.pv5_lane_display import pv5_oem_lane_codes
from openpilot.selfdrive.ui.onroad.pv5_driving_view import fresh_sample
from openpilot.selfdrive.ui.onroad.pv5_summary_road import _radar_ok, _road_caption
from openpilot.system.ui.lib.text_draw import draw_text_ui_style

# The existing Cluster entry points import these modules by their script names.
# Keep the import path change local to loading the on-demand road view.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'carrot' / 'cluster'))
try:
  from cluster_config import (
    CLUSTER_CAMERA_VIEW_MODE_EGO_BOTTOM, CLUSTER_RADAR_DISPLAY_PARAM, CLUSTER_RADAR_SOURCE_COLOR_PARAM, CLUSTER_THEME_PARAM,
    CLUSTER_RADAR_INFO_VEHICLE_SPEED_DISTANCE, DARK_CLUSTER_THEME, DEFAULT_LANE_WIDTH_M, EGO_FORWARD_M, MUTED, WHITE, current_cluster_theme,
    normalize_cluster_radar_display_mode, normalize_cluster_radar_source_color_mode,
  )
  from cluster_display import display_speed, format_radar_distance, speed_unit
  from cluster_models import ClusterUiState, DetectedVehicle, LaneMarking
  from cluster_route_replay import (
    car_state_corner_detections, front_lead_label_track_id, live_track_to_radar_point, model_lead_detections_from_model_v2,
    model_line_points, model_path_points_from_model_v2, road_edge_confidence_from_std, safe_optional_float,
  )
  from cluster_scene import PATH_BODY_LAYER_M, RADAR_STATIC_OBJECT_SPEED_KPH, Vec3, VehicleBox, apply_traffic_projection, build_cluster_scene
finally:
  sys.path.pop(0)


# Fraction of the road tile where the planned path meets the front bumper.
BUMPER_SCREEN_Y = .945
FOLLOWING, CUT_IN, DETECTED_LEAD, ORDINARY = range(4)


EMPTY_ROAD = ClusterUiState(
  speed_kph=0., accel_mps2=0., steering=0., speed_limit_kph=None, speed_limit_source=None,
  cruise_kph=None, cruise_display_state='off', gear_text=None, cruise_gap=None, lfa_active=None,
  left_signal=False, right_signal=False, left_blindspot=False, right_blindspot=False,
  lane_change=None, lane_change_phase='', lane_change_progress=0., highlight_lane=None,
  highlight_lane_offset=None, ego_lane_offset=0., road_view_lane_position=0.,
  camera_lane_center_offset_m=None, lane_width_m=DEFAULT_LANE_WIDTH_M, steering_angle_deg=None,
  surround_yaw_deg=0., surround_pitch_deg=0., surround_view_active=False, lanes=(), onroad=True,
  camera_view_mode=CLUSTER_CAMERA_VIEW_MODE_EGO_BOTTOM,
  radar_info_mode=CLUSTER_RADAR_INFO_VEHICLE_SPEED_DISTANCE,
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


CUT_IN_MAX_AGE_NS = 150_000_000
RADAR_LEAD_MAX_AGE_NS = 200_000_000
MODEL_PLAN_MAX_AGE_NS = 250_000_000


class RadarLeadHistory:
  """Retain the radar packet identities just long enough to join a plan."""
  def __init__(self):
    self._started_frame = None
    self._records = []

  def record(self, ui, now):
    radar = fresh_sample(ui.sm, 'radarState', ui.started_frame, now, .2)
    radar_ok = radar is not None and _radar_ok(radar.radarErrors)
    if self._started_frame != ui.started_frame or not radar_ok:
      self._records.clear()
      self._started_frame = ui.started_frame
    if not radar_ok:
      return
    mono_ns = ui.sm.logMonoTime['radarState']
    if self._records and mono_ns <= self._records[-1][0]:
      if mono_ns < self._records[-1][0]:
        self._records.clear()
      else:
        return
    ids = tuple(lead.radarTrackId if lead.status and lead.radar and lead.radarTrackId >= 0 else None
                for lead in (radar.leadOne, radar.leadTwo))
    self._records.append((mono_ns, radar.mdMonoTime, ids))
    cutoff = round(now * 1e9) - RADAR_LEAD_MAX_AGE_NS
    self._records = [record for record in self._records[-6:] if record[0] >= cutoff]

  def lookup(self, mono_ns, slot):
    for index, (stamp, model_ns, ids) in enumerate(self._records):
      if stamp == mono_ns:
        track_id = ids[slot]
        if track_id is not None and all(track_id in ids for _, _, ids in self._records[index+1:]):
          return model_ns, track_id
        break
    return 0, None


def _follow_label(sample, stamps, now_ns, radar, leads, history):
  if not leads:
    return None
  control = sample('carControl', .15)
  plan = sample('longitudinalPlan', .2)
  if control is None or not control.longActive or plan is None:
    return None
  lead_slot = {'lead0': 0, 'lead1': 1}.get(str(plan.longitudinalPlanSource))
  radar_ns, plan_ns, control_ns = (stamps[name] for name in ('radarState', 'longitudinalPlan', 'carControl'))
  reference_ns = plan.deprecated.radarStateMonoTime
  if (lead_slot is None or not (0 < reference_ns <= radar_ns <= now_ns and 0 < radar.mdMonoTime <= radar_ns)
      or not (reference_ns <= plan_ns <= control_ns <= now_ns)
      or now_ns - reference_ns > RADAR_LEAD_MAX_AGE_NS
      or now_ns - min(radar.mdMonoTime, plan.modelMonoTime) > MODEL_PLAN_MAX_AGE_NS):
    return None
  expected = ('L1', 'L2')[lead_slot]
  if reference_ns == radar_ns:
    model_ns = radar.mdMonoTime
    lead = next((lead for lead in leads if lead.label == expected), None)
  elif history is not None:
    model_ns, track_id = history.lookup(reference_ns, lead_slot)
    matches = [lead for lead in leads if track_id is not None and lead.radar_track_id == track_id]
    lead = next((lead for lead in matches if lead.label == expected), matches[0] if matches else None)
  else:
    return None
  if lead is None or not (0 < model_ns <= min(reference_ns, plan.modelMonoTime) and plan.modelMonoTime <= plan_ns):
    return None
  # The fast overlay retains the selected radarState slots. Its explicit
  # track ID is only for an overlaid leadOne, never for leadTwo.
  if plan.fastLeadMask & (1 << lead_slot):
    if not (reference_ns <= plan.liveTracksMonoTime <= plan_ns and lead.radar_track_id is not None
            and (lead_slot == 1 or plan.fastLeadTrackId == lead.radar_track_id)):
      return None
  return lead.label


def _vehicle_for_lead(lead, label, *, primary=False, cut_in=False):
  track_id = lead.radarTrackId if lead.radar and lead.radarTrackId >= 0 else None
  return DetectedVehicle(label, lead.dRel, -lead.yRel, source='radarState', primary=primary, cut_in=cut_in,
                         relative_speed_mps=lead.vRel if math.isfinite(lead.vRel) else None,
                         absolute_speed_kph=lead.vLead * 3.6 if math.isfinite(lead.vLead) else None,
                         radar_track_id=track_id, front_track_id=front_lead_label_track_id(lead, track_id))


def _cut_in_vehicles(radar, radar_ns, tracks_ns, now_ns, measured):
  # The confirmed list and risk lead have no source timestamp of their own.
  # Require both a current radar assessment and the same measured track.
  if not (0 < radar.mdMonoTime <= radar_ns <= now_ns and now_ns - radar.mdMonoTime <= CUT_IN_MAX_AGE_NS):
    return {}
  candidates = {}
  for lead in (radar.leadCutInRisk, *islice(radar.leadsCutIn, 32)):
    track_id = lead.radarTrackId
    if (lead.status and lead.radar and measured.get(track_id) is not None
        and 0. < lead.dRel <= 180. and abs(lead.yRel) <= 12. and math.isfinite(lead.vRel)):
      candidates[track_id] = _vehicle_for_lead(lead, f'T{track_id}', cut_in=True)

  for candidate in islice(radar.pv5CutInCandidates, 32):
    track_id, stamp = candidate.radarTrackId, candidate.sourceMonoTime
    raw = measured.get(track_id)
    if (raw is None or track_id in candidates or not 32 <= track_id <= 63 or raw.radarSource != 'frontRadar'
        or raw.pv5InMyLane != 2 or not stamp <= raw.pv5InMyLaneMonoTime <= tracks_ns
        or not (0 < stamp <= radar_ns and now_ns - stamp <= CUT_IN_MAX_AGE_NS)
        or not (.8 <= candidate.dRel <= 60. and abs(candidate.yRel) <= 12. and math.isfinite(candidate.vRel))):
      continue
    candidates[track_id] = DetectedVehicle(f'T{track_id}', candidate.dRel, -candidate.yRel, source='radarState',
                                           relative_speed_mps=candidate.vRel, cut_in=True,
                                           radar_track_id=track_id, front_track_id=track_id)
  return candidates


def _radar_inputs(sample, stamps, now_ns, speed_kph, history, valid_car, tracks, show_front):
  leads = []
  radar = sample('radarState', .35)
  radar_ok = radar is not None and _radar_ok(radar.radarErrors)
  if radar is not None:
    for label, lead in (('L1', radar.leadOne), ('L2', radar.leadTwo)):
      if (lead.status and (not lead.radar or radar_ok)
          and 0. < lead.dRel <= 180. and abs(lead.yRel) <= 12.):
        leads.append(_vehicle_for_lead(lead, label, primary=True))
  follow_label = _follow_label(sample, stamps, now_ns, radar, leads, history) if valid_car else None
  if (len(leads) == 2 and leads[0].radar_track_id is not None
      and leads[0].radar_track_id == leads[1].radar_track_id):
    leads = [leads[int(follow_label == 'L2')]]

  points = []
  measured = {}
  if tracks is not None and _radar_ok(tracks.errors):
    tracks_ns = stamps['liveTracks']
    fresh_measurements = radar_ok and 0 <= now_ns - tracks_ns <= CUT_IN_MAX_AGE_NS
    for index, obj in enumerate(islice(tracks.points, 64)):
      if obj.measured and math.isfinite(obj.yRel):
        point = live_track_to_radar_point(obj, index, speed_kph, allow_legacy_corner_ids=True)
        if point is not None:
          points.append((point, obj.trackId))
          if fresh_measurements and math.isfinite(obj.vRel):
            measured[obj.trackId] = obj if obj.trackId not in measured else None

  cut_ins = _cut_in_vehicles(radar, stamps['radarState'], tracks_ns, now_ns, measured) if measured else {}
  for index, lead in enumerate(leads):
    if cut_ins.pop(lead.radar_track_id, None) is not None:
      leads[index] = replace(lead, cut_in=True)

  vehicles = (*leads, *cut_ins.values())
  vehicle_ids = {vehicle.radar_track_id for vehicle in vehicles if vehicle.radar_track_id is not None}
  # Keep the HUD's corner stream precedence before removing duplicate identities.
  corner_points = [item for item in points if item[0].source == 'cornerRadar']
  selected = corner_points or points
  if show_front and corner_points:
    selected = [item for item in points if item[0].source == 'cornerRadar' or item[0].front_track_id is not None]
  display_points = tuple(point for point, track_id in selected if track_id not in vehicle_ids)
  return vehicles, display_points, follow_label


def _early_bsd_sides(ui, now):
  cp = getattr(ui, 'CP', None)
  if cp is None or cp.notCar or cp.carFingerprint != 'KIA_PV5':
    return False, False
  car = fresh_sample(ui.sm, 'carState', ui.started_frame, now, EARLY_MAX_AGE_NS / 1e9)
  if car is None:
    return False, False
  left, right = bsd_remaining_ns(car, ui.sm.logMonoTime['carState'], round(now * 1e9))
  return bool(left), bool(right)


def _scene_input(ui, now, radar_history=None, early=(False, False), traffic_project=project_hud_lane_traffic):
  def sample(name, age):
    return fresh_sample(ui.sm, name, ui.started_frame, now, age)

  car = sample('carState', .5)
  valid_car = car is not None and car.canValid and not car.canTimeout
  if valid_car and str(car.gearShifter) == 'reverse':
    return EMPTY_ROAD, '', None
  now_ns = round(now * 1e9)
  codes = pv5_oem_lane_codes(car, now_ns) if valid_car else (-1, -1)
  model = sample('modelV2', .25)
  lanes, path, width = _model_geometry(model, codes)
  (left_edge, left_distance, left_confidence), (right_edge, right_distance, right_confidence) = _road_edges(model)
  speed_kph = car.vEgo * 3.6 if valid_car and math.isfinite(car.vEgo) else 0.
  cp = getattr(ui, 'CP', None)
  real_pv5 = cp is not None and not cp.notCar and cp.carFingerprint == 'KIA_PV5'
  tracks = sample('liveTracks', .2)
  stamps = ui.sm.logMonoTime
  leads, points, follow_label = _radar_inputs(sample, stamps, now_ns, speed_kph, radar_history, valid_car, tracks, real_pv5)
  model_leads = model_lead_detections_from_model_v2(model) if model is not None else ()
  corner_detections = car_state_corner_detections(car) if valid_car else ()
  state = replace(
    EMPTY_ROAD, lanes=lanes, model_path=path, lane_width_m=width,
    speed_kph=speed_kph, is_real_pv5=real_pv5,
    left_road_edge_points=left_edge, right_road_edge_points=right_edge,
    left_road_edge_offset=left_edge[0].lateral_m / width if left_edge else None,
    right_road_edge_offset=right_edge[0].lateral_m / width if right_edge else None,
    left_road_edge_confidence=left_confidence, right_road_edge_confidence=right_confidence,
    left_road_edge_distance_m=left_distance, right_road_edge_distance_m=right_distance,
    left_signal=valid_car and car.leftBlinker, right_signal=valid_car and car.rightBlinker,
    left_blindspot=valid_car and (car.leftBlindspot or early[0]),
    right_blindspot=valid_car and (car.rightBlindspot or early[1]),
    detected_vehicles=(*leads, *model_leads, *corner_detections), radar_points=points,
  )
  if real_pv5:
    projection = traffic_project(model, tracks, now_ns=now_ns, model_event_ns=stamps['modelV2'],
                                          tracks_event_ns=stamps['liveTracks'], tracks_valid=valid_car and tracks is not None,
                                          suppress_outside_road=True)
    state = apply_traffic_projection(state, projection)
  return state, _road_caption(ui, now, car), follow_label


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
    self._next_sample = -math.inf
    self._target_fps = None
    self._projection_input = None
    self._early_bsd = (False, False)
    self._draw_strips = ()
    self._draw_markers = []
    self._highlights = []
    self._labels = []
    self._caption = ''
    self._has_data = False
    self._settings_time = -math.inf
    self._theme = DARK_CLUSTER_THEME
    self._settings = {}
    self._radar_history = RadarLeadHistory()
    self._traffic_cache = HudLaneTrafficCache()

  def close(self):
    self._tile = None

  def _add_bonnet(self, anchor, rect):
    # Only the bonnet and the lower rim of the windscreen are in view.
    # Screen-sized, neutral paint keeps this origin distinct from radar targets.
    half_width = min(.115 * rect.height, .14 * rect.width)
    height = rect.height * (1. - BUMPER_SCREEN_Y)
    for half_span, top, color in ((half_width, 0., self._theme.muted), (half_width * .88, .67, self._theme.gauge_bg)):
      points = []
      for x, shoulder in ((-1., .62), (-.84, .15), (-.55, .02), (0., 0.), (.55, .02), (.84, .15), (1., .62)):
        px = anchor.x + x * half_span
        py = anchor.y + height * (top + (1. - top) * shoulder)
        points.extend((rl.Vector2(px, py), rl.Vector2(px, rect.y + rect.height)))
      self._draw_strips.append((_triangle_points(points), len(points), rl.Color(*color, 255)))

  def _read_settings(self, ui, now):
    if 0 <= now - self._settings_time < 1.:
      return
    self._settings_time = now
    params = getattr(ui, 'params', None)
    get = params.get if params is not None else {}.get
    self._theme = current_cluster_theme(get(CLUSTER_THEME_PARAM))
    self._settings = {
      'radar_display_mode': normalize_cluster_radar_display_mode(get(CLUSTER_RADAR_DISPLAY_PARAM)),
      'radar_source_color_mode': normalize_cluster_radar_source_color_mode(get(CLUSTER_RADAR_SOURCE_COLOR_PARAM)),
    }

  def _sample(self, rect, ui, now, early=(False, False)):
    self._read_settings(ui, now)
    state, self._caption, following_label = _scene_input(ui, now, self._radar_history, early, self._traffic_cache.project)
    state = replace(state, **self._settings)
    projection_input = (rect.x, rect.y, rect.width, rect.height, ui.is_metric,
                        state, self._theme, following_label)
    if projection_input == self._projection_input:
      return
    self._projection_input = projection_input
    self._has_data = bool(state.lanes or state.model_path or state.detected_vehicles or state.radar_points
                          or state.left_road_edge_points or state.right_road_edge_points)
    self._draw_strips = []
    self._draw_markers.clear()
    self._highlights.clear()
    self._labels.clear()
    if not self._has_data:
      return
    scene = build_cluster_scene(state, theme=self._theme)
    camera = scene.camera
    cx, cy, cz = _xyz(camera.position)
    dy, dz = camera.target.y - cy, camera.target.z - cz
    norm = math.hypot(dy, dz)
    pitch_y, pitch_z = dy / norm, dz / norm
    focal = rect.height / (2. * math.tan(math.radians(camera.fovy_deg) / 2.))
    # Raise the virtual camera until the path origin projects onto the bonnet.
    # Keep the HUD bottom view's lens angle, pitch and ground distances.
    if not state.is_real_pv5:
      bumper_ray = (.5 - BUMPER_SCREEN_Y) * rect.height / focal
      cz = PATH_BODY_LAYER_M - (EGO_FORWARD_M - cy) * (pitch_z + bumper_ray * pitch_y) / (pitch_y - bumper_ray * pitch_z)
    else:
      # Back up along the optical axis to keep the existing HUD ego body fully visible.
      rear = min((v.center.y - .5 * v.length_m for v in scene.vehicles if not v.source and not v.label),
                 default=EGO_FORWARD_M)
      ray = (.5 - .92) * rect.height / focal
      cy = rear + cz * (pitch_y - ray * pitch_z) / (pitch_z + ray * pitch_y)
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
        if not state.is_real_pv5 and not obj.source and not obj.label:
          front_x = obj.center.x + .5 * obj.length_m * obj.forward_x
          self._add_bonnet(project(Vec3(front_x, EGO_FORWARD_M, PATH_BODY_LAYER_M)), rect)
          continue
        role = ORDINARY
        if obj.primary and obj.label == following_label:
          role = FOLLOWING
        elif obj.cut_in:
          role = CUT_IN
        elif obj.primary and obj.label == 'L1':
          role = DETECTED_LEAD
        box = self._add_vehicle(project, obj)
        if role in (FOLLOWING, CUT_IN):
          self._add_highlight(box, role)
        p = rl.Vector2(box.x + box.width * .5, box.y)
        self._add_vehicle_label(obj, p, ui.is_metric, role, box.y + box.height if role == CUT_IN else None)
      else:
        p = project(obj.center)
        edge = project(Vec3(obj.center.x + obj.radius_m, obj.center.y, obj.center.z))
        half_size = max(2., abs(edge.x - p.x))
        self._draw_markers.append((rl.Rectangle(p.x - half_size, p.y - half_size, 2 * half_size, 2 * half_size),
                                   rl.Color(*obj.color)))
    self._layout_labels(rect)

  def _add_vehicle_label(self, vehicle, point, metric, role, label_below):
    if not vehicle.label:
      return
    speed = vehicle.absolute_speed_kph
    has_speed = speed is not None and math.isfinite(speed)
    stopped = has_speed and abs(speed) <= RADAR_STATIC_OBJECT_SPEED_KPH
    speed_text = ''
    if has_speed and (role < DETECTED_LEAD or not stopped):
      speed_text = f'{display_speed(speed, metric):.0f} {speed_unit(metric)}'
    distance = vehicle.longitudinal_m
    show_distance = vehicle.primary or vehicle.cut_in or not stopped
    distance_text = format_radar_distance(distance, metric) if show_distance and distance is not None and distance > 0. else ''
    status = '추종' if role == FOLLOWING else '끼어들기 후보' if role == CUT_IN else ''
    if distance_text or speed_text or status:
      self._labels.append((role, abs(distance or 0.), point, distance_text, speed_text, status, label_below))

  def _role_color(self, role):
    if role == FOLLOWING:
      return rl.Color(90, 235, 255, 255) if self._theme.is_dark else rl.Color(0, 104, 135, 255)
    return rl.Color(255, 162, 78, 255) if self._theme.is_dark else rl.Color(151, 63, 0, 255)

  def _layout_labels(self, rect):
    tile_scale = min(rect.width / 940., rect.height / 480.)
    groups = sorted(self._labels, key=lambda label: label[:2])
    self._labels.clear()
    occupied = []
    for role, _, point, distance, speed, status, label_below in groups:
      size = (28. if role < DETECTED_LEAD else 20. if role == DETECTED_LEAD else 17.) * tile_scale
      lines = [(text, font_size, color_role) for text, font_size, color_role in (
        (status, 20. * tile_scale, role), (distance, size * 1.08, ORDINARY), (speed, size, ORDINARY),
      ) if text]
      height = sum(font_size for _, font_size, _ in lines) * 1.15
      width = max(sum(1. if ord(char) > 127 else .68 for char in text) * font_size for text, font_size, _ in lines)
      left = point.x - width / 2.
      top = point.y - 5. * tile_scale - height
      if label_below is not None and label_below + 5. * tile_scale + height <= rect.y + rect.height:
        top = label_below + 5. * tile_scale
      if role != FOLLOWING and (left < rect.x or left + width > rect.x + rect.width or top < rect.y
                                or top + height > rect.y + rect.height):
        continue
      left = max(rect.x, min(rect.x + rect.width - width, left))
      top = max(rect.y, min(rect.y + rect.height - height, top))
      right, bottom = left + width, top + height
      if any(left < r and l < right and top < b and t < bottom for l, t, r, b in occupied):
        continue
      occupied.append((left, top, right, bottom))
      for text, font_size, color_role in lines:
        self._labels.append((text, left + width / 2., top + font_size / 2., font_size, color_role))
        top += font_size * 1.15
      if len(occupied) == 12:
        break

  def _add_highlight(self, box, role):
    left, right = box.x, box.x + box.width
    top, bottom = box.y, box.y + box.height
    gap = max(2., box.width * .075)
    color = self._role_color(role)
    thickness = max(2., box.width * .045)
    if role == FOLLOWING:
      # An upright bracket below the tracked target leaves the roof and label clear.
      x1, x2 = left - gap, right + gap
      y = bottom + gap
      segments = ((x1, y - .36 * box.height, x1, y), (x1, y, x2, y), (x2, y, x2, y - .36 * box.height))
    else:
      # Opposing chevrons stay distinct from the solid following bracket.
      mid = (top + bottom) * .5
      span = max(3., box.height * .21)
      segments = ((left - gap - span, mid - span, left - gap, mid),
                  (left - gap, mid, left - gap - span, mid + span),
                  (right + gap + span, mid - span, right + gap, mid),
                  (right + gap, mid, right + gap + span, mid + span))
    self._highlights.extend((rl.Vector2(x1, y1), rl.Vector2(x2, y2), thickness, color) for x1, y1, x2, y2 in segments)

  def _add_vehicle(self, project, vehicle):
    w = vehicle.width_m * .68 / 2.
    length = vehicle.length_m * .64 / 2.
    z = vehicle.height_m * .45
    x, y, _ = _xyz(vehicle.center)

    def corner(side, end, height):
      return project(Vec3(x + vehicle.right_x * side + vehicle.forward_x * end,
                          y + vehicle.right_y * side + vehicle.forward_y * end, height))

    def face(a, b, c, d, color):
      cross = (b.x - a.x) * (d.y - a.y) - (b.y - a.y) * (d.x - a.x)
      if cross >= 0.:
        return
      self._draw_strips.append((_triangle_points((a, b, d, c)), 4, rl.Color(*color)))

    base = tuple(corner(side, end, .035) for side, end in ((-w, -length), (w, -length), (w, length), (-w, length)))
    top = tuple(corner(side, end, z + .035) for side, end in ((-w, -length), (w, -length), (w, length), (-w, length)))
    # Follow the outer perimeter so projected winding selects the camera-facing
    # walls. In particular, oncoming traffic shows its front instead of its rear.
    face(base[3], base[0], top[0], top[3], vehicle.side_color)
    face(base[1], base[2], top[2], top[1], vehicle.side_color)
    face(base[0], base[1], top[1], top[0], vehicle.rear_color)
    face(base[2], base[3], top[3], top[2], vehicle.body_color)
    face(top[0], top[1], top[2], top[3], vehicle.top_highlight)

    corners = (*base, *top)
    left, right = min(p.x for p in corners), max(p.x for p in corners)
    top_y, bottom = min(p.y for p in corners), max(p.y for p in corners)
    return rl.Rectangle(left, top_y, right - left, bottom - top_y)

  def render(self, rect, ui, now, target_fps=None) -> bool:
    if rect.width <= 0 or rect.height <= 0:
      return self._theme.is_dark
    self._radar_history.record(ui, now)
    key = (ui.started_frame, rect.x, rect.y, rect.width, rect.height)
    early = _early_bsd_sides(ui, now)
    interval = 1. / target_fps if target_fps else .125
    reset = self._tile != key or self._target_fps != target_fps or now < self._sample_time
    tolerance = .000001
    due = now + tolerance >= self._next_sample
    if reset or due or early != self._early_bsd:
      if self._tile is not None and self._tile[0] != key[0]:
        self._projection_input = None
      self._sample(rect, ui, now, early)
      self._tile, self._early_bsd, self._sample_time = key, early, now
      if reset:
        self._target_fps, self._next_sample = target_fps, now + interval
      elif due:
        # Advance from the scheduled deadline so 15 FPS survives 20 Hz UI ticks.
        elapsed_periods = int(max(0., now + tolerance - self._next_sample) / interval)
        self._next_sample += (1 + elapsed_periods) * interval
    rl.draw_rectangle_rec(rect, rl.Color(*self._theme.bg, 255))
    for points, count, color in self._draw_strips:
      rl.rl.DrawTriangleStrip(points, count, color)
    for box, color in self._draw_markers:
      rl.draw_rectangle_rec(box, color)
    scale = min(rect.width / 940., rect.height / 480.)
    for a, b, thickness, color in self._highlights:
      rl.draw_line_ex(a, b, thickness, color)
    text_color = rl.Color(*self._theme.text, 255)
    if target_fps is not None:
      draw_text_ui_style(f'목표 {target_fps} FPS', rect.x + rect.width - 18 * scale, rect.y + 12 * scale,
                         28 * scale, text_color, align='right_top', y_offset=0, border_width=0, shadow_offset=0)
    for text, x, y, font_size, role in self._labels:
      color = self._role_color(role) if role != ORDINARY else text_color
      draw_text_ui_style(text, x, y, font_size, color, align='center', y_offset=0)
    if not self._has_data:
      draw_text_ui_style('표시할 차선·물체 없음', rect.x + rect.width / 2, rect.y + rect.height / 2,
                         25 * scale, rl.LIGHTGRAY, align='center', y_offset=0, border_width=0, shadow_offset=0)
    if self._caption:
      draw_text_ui_style(self._caption, rect.x + 18 * scale, rect.y + 12 * scale, 30 * scale, text_color,
                         align='left_top', y_offset=0, border_width=0, shadow_offset=0)
    return self._theme.is_dark


def _xyz(point):
  return point.x, point.y, point.z
