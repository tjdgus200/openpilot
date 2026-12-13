"""Validated, display-only PV5 OEM navigation and model evidence."""
from dataclasses import dataclass
import math


MAP_LANE_TTL_NS = 10_000_000_000
TBT_TTL_NS = 3_000_000_000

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


class RoadEdgeEstimateStability:
  """Require one-sided edge evidence to remain stable before showing it."""
  def __init__(self):
    self._reset()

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


def pv5_nav_advisory(car_state, model, now_ns: int, *, is_real_pv5: bool, car_fresh: bool,
                     model_fresh: bool, model_stamp_ns: int | None = None,
                     edge_stability: RoadEdgeEstimateStability | None = None) -> Pv5NavAdvisory:
  """Read retained OEM CAN fields and already-produced model outputs only."""
  if (not is_real_pv5 or not car_fresh or car_state is None
      or not getattr(car_state, "canValid", False) or getattr(car_state, "canTimeout", True)):
    if edge_stability is not None:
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
    if (not signaled and not maneuver_active and not lane_change_active
        and left_prob is not None and left_prob >= 0.7 and right_prob is not None and right_prob >= 0.7):
      road_edge_side = edge_stability.update(edge_candidates, now_ns, model_stamp_ns) if edge_stability is not None else None
    elif edge_stability is not None:
      edge_stability.update((), now_ns, model_stamp_ns)
  elif edge_stability is not None:
    edge_stability.update((), now_ns, model_stamp_ns)

  return Pv5NavAdvisory(lane_count, turn_label, turn_distance, left_prob, right_prob, road_edge_side)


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
    parts.append(f"지도상 {advisory.map_lane_count}차로")
  if advisory.turn_label is not None and advisory.turn_distance_m is not None:
    parts.append(f"{advisory.turn_label} {format_distance(advisory.turn_distance_m, metric)}")
  if advisory.road_edge_side in ("left", "right"):
    side = "왼쪽" if advisory.road_edge_side == "left" else "오른쪽"
    parts.append(f"{side} 도로 경계 추정")
  return "  ·  ".join(parts)
