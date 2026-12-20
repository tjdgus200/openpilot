"""Validated, display-only PV5 OEM navigation and model evidence."""
from dataclasses import dataclass
import math


MAP_LANE_TTL_NS = 10_000_000_000
TBT_TTL_NS = 3_000_000_000


def pv5_position(carrot, now, fresh):
  """Return (managed, fix). Never bypass a receiver rejection with raw GPS."""
  until = getattr(carrot, 'pv5PositionUntil', 0)
  if not until:
    return False, None
  if (fresh and until > 1 and 0 < carrot.positionFixMonoTime <= now * 1e9 < until
      and 0 <= now - carrot.positionMonoTime / 1e9 < .5 and carrot.positionHeadingValid
      and now - carrot.positionFixMonoTime / 1e9 < 2 and -85.05112878 <= carrot.xPosLat <= 85.05112878
      and -180 <= carrot.xPosLon <= 180 and (carrot.xPosLat or carrot.xPosLon)
      and 0 <= carrot.xPosAngle < 360 and 0 <= carrot.xPosSpeed <= 324):
    return True, (carrot.xPosLat, carrot.xPosLon, carrot.xPosAngle, carrot.xPosSpeed / 3.6, carrot.positionFixMonoTime / 1e9)
  return True, None


# Checked against the authoritative PV5 stock guidance decoder. Keep this small
# table in common so the isolated Jetson HUD archive can render without importing
# the entire vehicle navigation stack.
_TURNS = {
  1: "좌회전", 2: "우회전", 3: "좌측 분기", 4: "우측 분기",
  6: "요금소", 7: "유턴", 8: "목적지", 9: "직진",
}
_SLIGHT_LEFT = "좌측 방향"
_EXIT_RIGHT = "우측 출구"
_ENTRY_RIGHT = "고속도로 진입"
_EXIT_RIGHT_ICONS = frozenset((0xA4, 0x11, 0x51, 0x93, 0x95))


def pv5_turn_display_label(turn_info, icon):
  if type(turn_info) is not int or turn_info not in _TURNS or type(icon) is not int or not 0 <= icon <= 0xFF:
    return None
  if turn_info == 1 and icon in (0x47, 0x0D):
    return _SLIGHT_LEFT
  if icon == 0xA1:
    return _ENTRY_RIGHT
  if icon in _EXIT_RIGHT_ICONS or (icon == 0x2C and turn_info in (2, 4)):
    return _EXIT_RIGHT
  return _TURNS[turn_info]


@dataclass(frozen=True)
class Pv5NavAdvisory:
  map_lane_count: int | None = None
  turn_label: str | None = None
  turn_distance_m: float | None = None
  left_lane_probability: float | None = None
  right_lane_probability: float | None = None
  road_edge_side: str | None = None
  estimated_lane: int | None = None


class RoadEdgeEstimateStability:
  """Require one-sided edge evidence to remain stable before showing it."""
  def __init__(self):
    self._reset()
    self.lane_tracker = LaneTracker()

  def update(self, candidates, now_ns, sample_stamp_ns):
    if len(candidates) != 1 or type(sample_stamp_ns) is not int or sample_stamp_ns <= 0 or now_ns <= 0:
      self._reset()
      return None
    side = candidates[0]
    if (side != self._side or now_ns <= self._last_ns or now_ns - self._last_ns > 500_000_000
        or sample_stamp_ns < self._last_sample_ns):
      self._side = side
      self._since_ns = now_ns
      self._samples = 0
      self._last_sample_ns = 0
    self._last_ns = now_ns
    if sample_stamp_ns > self._last_sample_ns:
      self._samples += 1
      self._last_sample_ns = sample_stamp_ns
    if self._samples >= 4 and now_ns - self._since_ns >= 500_000_000:
      return side
    return None

  def _reset(self):
    self._side = None
    self._since_ns = self._last_ns = self._last_sample_ns = self._samples = 0


def _fresh_source_stamp(stamp, now_ns, ttl_ns):
  return type(stamp) is int and 0 < stamp <= now_ns and now_ns - stamp <= ttl_ns


def _probability(values, index):
  try:
    value = float(values[index])
  except (IndexError, TypeError, ValueError, OverflowError):
    return None
  return value if math.isfinite(value) and 0.0 <= value <= 1.0 else None


def _observed_lane(model, total, camera):
  """Constrain the one-based lane from the left using near-field model geometry."""
  try:
    lines, edges = model.laneLines, model.roadEdges
    probs = model.laneLineProbs
    if len(lines) != 4 or len(edges) != 2 or len(probs) != 4 or len(model.roadEdgeStds) != 2:
      return None
    if any(not 0.7 <= probs[i] <= 1 or not 0 <= model.laneLineStds[i] <= 0.35 for i in (1, 2)):
      return None
    if camera != sum(p > 0.5 for p in probs) or any(0.5 <= probs[i] < 0.65 for i in (0, 3)):
      return None
    if total == 2 and (camera != 3 or max(model.roadEdgeStds) > 0.4):
      return None
    if not lines[1].y[0] < -0.4 or not lines[2].y[0] > 0.4:
      return None
    # A visible adjacent strip excludes the outermost lane on that side.
    # Its absence alone says nothing about a shoulder or a missed marking.
    lower, upper = 1, total
    near_edges = [0, 0]
    for i in (0, 4, 8):
      width = lines[2].y[i] - lines[1].y[i]
      if not 2.5 <= width <= 4.6:
        return None
      for side, inner, outer, sign in ((0, 1, 0, -1), (1, 2, 3, 1)):
        if not 0 <= probs[outer] <= 1:
          return None
        adjacent = probs[outer] >= 0.65
        if adjacent:
          adjacent_width = sign * (lines[outer].y[i] - lines[inner].y[i])
          if not 2.4 <= adjacent_width <= 4.8:
            return None
          if side == 0:
            lower = max(lower, 2)
          else:
            upper = min(upper, total - 1)
        uncertainty = model.roadEdgeStds[side]
        if not math.isfinite(uncertainty) or uncertainty < 0:
          return None
        if uncertainty > 0.4:
          continue
        gap = sign * (edges[side].y[i] - lines[inner].y[i])
        if not math.isfinite(gap) or gap < 0:
          return None
        if total == 2 and adjacent and not 0.8 <= gap / width <= 1.85:
          return None
        # For two lanes both road edges must be reliable. Allow a shoulder
        # narrower than a full lane, with the opposite strip accounted for.
        near_limit = min(2.2, 0.8 * width) if total == 2 else 1.2
        if 0.1 <= gap <= near_limit and probs[outer] < 0.5:
          near_edges[side] += 1
        elif gap < 1.5 and adjacent:
          return None
    if near_edges[0] == 3:
      upper = min(upper, 1)
    if near_edges[1] == 3:
      lower = max(lower, total)
    if lower == upper and 3 in near_edges:
      return lower
    # Interior lanes on wider roads need independently consistent distances
    # to both edges, including a narrow shoulder allowance on each side.
    if max(model.roadEdgeStds) > 0.4 or min(probs[0], probs[3]) < 0.65:
      return None
    candidate = None
    for i in (0, 4, 8):
      width = lines[2].y[i] - lines[1].y[i]
      left_gap = lines[1].y[i] - edges[0].y[i]
      right_gap = edges[1].y[i] - lines[2].y[i]
      lane = 1 + int(left_gap / width)
      if (not lower <= lane <= upper or candidate is not None and candidate != lane
          or not 0.1 <= left_gap - (lane - 1) * width <= 1.2
          or not 0.1 <= right_gap - (total - lane) * width <= 1.2):
        return None
      candidate = lane
    return candidate
  except (AttributeError, IndexError, TypeError, ValueError, OverflowError):
    return None


class LaneTracker:
  """Display only. Reacquire after a maneuver instead of counting blinker events."""
  def __init__(self):
    self.reset()

  def reset(self):
    self._candidate = None
    self._first = self._last = self._last_model = self._last_camera = self._samples = 0

  def update(self, car, model, total, now, stamp):
    camera_stamp = getattr(car, "pv5CameraLineCountMonoTime", 0)
    camera = getattr(car, "pv5CameraLineCountCandidate", None)
    speed = getattr(car, "vEgo", None)
    # 0x230 is only a corroborating observation. Never convert its count to a lane number.
    if (total is None or total < 2 or type(stamp) is not int or stamp <= 0
        or str(getattr(car, "gearShifter", "")).lower() != "drive"
        or type(speed) not in (int, float) or not math.isfinite(speed) or speed < 8
        or not _fresh_source_stamp(car.pv5VehicleMapLaneCountMonoTime, now, 1_000_000_000)
        or not _fresh_source_stamp(camera_stamp, now, 150_000_000)
        or type(camera) is not int or camera not in (3, 4)):
      self.reset()
      return None
    if (now < self._last or now - self._last > 250_000_000 or stamp < self._last_model
        or camera_stamp < self._last_camera or stamp - self._last_model > 250_000_000):
      self.reset()
    if stamp != self._last_model or not self._candidate or self._candidate[:2] != (total, camera):
      lane = _observed_lane(model, total, camera)
      if lane is None:
        self.reset()
        return None
      if self._candidate != (total, camera, lane):
        self.reset()
        self._candidate = (total, camera, lane)
        self._first = now
      if camera_stamp > self._last_camera:
        self._samples += 1
        self._last_camera = camera_stamp
      self._last_model = stamp
      self._last = now
    if self._samples >= 5 and self._last - self._first >= 750_000_000:
      return self._candidate[2]
    return None


def lane_count_label(total, estimated):
  if estimated is not None:
    return f"현재 {estimated}차로 추정 · 전체 {total}차로"
  return f"지도상 {total}차로"


def pv5_nav_advisory(car_state, model, now_ns: int, *, is_real_pv5: bool, car_fresh: bool,
                     model_fresh: bool, model_stamp_ns: int | None = None,
                     edge_stability: RoadEdgeEstimateStability | None = None) -> Pv5NavAdvisory:
  """Read retained OEM CAN fields and already-produced model outputs only."""
  if (not is_real_pv5 or not car_fresh or car_state is None
      or not getattr(car_state, "canValid", False) or getattr(car_state, "canTimeout", True)):
    if edge_stability is not None:
      edge_stability.lane_tracker.reset()
      edge_stability.update((), now_ns, model_stamp_ns)
    return Pv5NavAdvisory()

  lane_count = None
  lane_stamp = getattr(car_state, "pv5VehicleMapLaneCountMonoTime", 0)
  lane_code = getattr(car_state, "pv5VehicleMapLaneCountCode", 0)
  if (getattr(car_state, "pv5VehicleMapLaneCountValid", False)
      and _fresh_source_stamp(lane_stamp, now_ns, MAP_LANE_TTL_NS)
      and type(lane_code) is int and 1 <= lane_code <= 7):
    lane_count = lane_code

  turn_label, turn_distance = None, None
  turn_stamp = getattr(car_state, "pv5VehicleTbtMonoTime", 0)
  turn_info = getattr(car_state, "pv5VehicleTbtTurnInfo", -1)
  distance = getattr(car_state, "pv5VehicleTbtDistanceM", math.nan)
  if (getattr(car_state, "pv5VehicleTbtValid", False)
      and _fresh_source_stamp(turn_stamp, now_ns, TBT_TTL_NS)):
    try:
      distance = float(distance)
    except (TypeError, ValueError, OverflowError):
      distance = math.nan
    if math.isfinite(distance) and 0.0 <= distance <= 2_000_000.0:
      turn_label, turn_distance = pv5_turn_display_label(turn_info, getattr(car_state, "pv5VehicleTbtIcon", -1)), distance

  left_prob = right_prob = None
  road_edge_side = None
  estimated_lane = None
  if model_fresh and model is not None:
    lane_probs = getattr(model, "laneLineProbs", ())
    edge_stds = getattr(model, "roadEdgeStds", ())
    left_prob = _probability(lane_probs, 1)
    right_prob = _probability(lane_probs, 2)
    edge_candidates = []
    signaled = bool(getattr(car_state, "leftBlinker", False) or getattr(car_state, "rightBlinker", False))
    maneuver_active = turn_label is not None and turn_distance is not None
    lane_change_active = False
    try:
      lane_change_direction = str(model.meta.laneChangeDirection).lower()
      lane_change_state = str(model.meta.laneChangeState).lower()
      lane_change_active = lane_change_direction not in ("none", "unknown", "0", "") or lane_change_state not in ("off", "none", "unknown", "0", "")
    except (AttributeError, TypeError, ValueError):
      lane_change_active = True
    for index, field in ((0, "distanceToRoadEdgeLeft"), (1, "distanceToRoadEdgeRight")):
      std = _probability(edge_stds, index)
      try:
        distance = float(getattr(model.meta, field))
        edge = model.roadEdges[index]
        current = model.laneLines[1 if index == 0 else 2]
        geometry_ok = len(edge.x) >= 9 and len(edge.y) >= 9 and len(current.x) >= 9 and len(current.y) >= 9
        outer_line_probability = _probability(model.laneLineProbs, 0 if index == 0 else 3)
        inner_samples = (current.y[0], current.y[4], current.y[8])
        edge_samples = (edge.y[0], edge.y[4], edge.y[8])
        # Model lateral +Y is right; the left edge is therefore more negative.
        gaps = tuple((c - e) if index == 0 else (e - c) for c, e in zip(inner_samples, edge_samples, strict=True))
        near_lane_geometry = all(math.isfinite(float(gap)) and 0.1 <= float(gap) <= 1.2 for gap in gaps)
      except (AttributeError, IndexError, TypeError, ValueError, OverflowError):
        continue
      if (std is not None and std <= 0.4 and geometry_ok and math.isfinite(distance)
          and 0.25 <= distance <= 8.0 and outer_line_probability is not None
          and outer_line_probability < 0.5 and near_lane_geometry):
        edge_candidates.append("left" if index == 0 else "right")
    if edge_stability is not None:
      if signaled or lane_change_active or (maneuver_active and turn_distance <= 150):
        edge_stability.lane_tracker.reset()
      else:
        estimated_lane = edge_stability.lane_tracker.update(car_state, model, lane_count, now_ns, model_stamp_ns)
    if (not signaled and not maneuver_active and not lane_change_active
        and left_prob is not None and left_prob >= 0.7 and right_prob is not None and right_prob >= 0.7):
      road_edge_side = edge_stability.update(edge_candidates, now_ns, model_stamp_ns) if edge_stability is not None else None
    elif edge_stability is not None:
      edge_stability.update((), now_ns, model_stamp_ns)
  elif edge_stability is not None:
    edge_stability.lane_tracker.reset()
    edge_stability.update((), now_ns, model_stamp_ns)

  return Pv5NavAdvisory(lane_count, turn_label, turn_distance, left_prob, right_prob, road_edge_side, estimated_lane)


def format_distance(distance_m: float, metric: bool = True) -> str:
  if not math.isfinite(distance_m) or distance_m < 0:
    return ""
  if not metric:
    feet = distance_m * 3.28084
    return f"{feet / 5280:.1f} mi" if feet >= 5280 else f"{feet:.0f} ft"
  return f"{distance_m / 1000:.1f} km" if distance_m >= 1000 else f"{distance_m:.0f} m"


def advisory_text(advisory: Pv5NavAdvisory, *, metric: bool = True) -> str:
  parts = []
  if advisory.map_lane_count is not None:
    parts.append(lane_count_label(advisory.map_lane_count, advisory.estimated_lane))
  if advisory.turn_label is not None and advisory.turn_distance_m is not None:
    turn = f"{advisory.turn_label} {format_distance(advisory.turn_distance_m, metric)}"
    parts.insert(0 if advisory.estimated_lane is not None else len(parts), turn)
  if advisory.estimated_lane is None and advisory.road_edge_side in ("left", "right"):
    side = "왼쪽" if advisory.road_edge_side == "left" else "오른쪽"
    parts.append(f"{side} 도로 경계 추정")
  return "  ·  ".join(parts)
