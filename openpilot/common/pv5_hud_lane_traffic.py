"""Display-only classification of measured PV5 radar points against ModelV2 lanes.

Coordinates are measured radar positions transformed into the native display
frame: forward=dRel, right-positive lateral=-yRel. The stateful HUD cache may
smooth small lateral jitter; lane curves never snap coordinates. Display only.
"""
from dataclasses import dataclass
import math

MODEL_TTL_NS = RADAR_TTL_NS = 200_000_000
MODEL_RADAR_SKEW_NS = 100_000_000
MIN_RANGE_M, MAX_RANGE_M = 2.0, 80.0
RADAR_TO_MODEL_M = 1.52
BOUNDARY_BAND_M = .15
LANE_HOLD_NS = 300_000_000
MOTION_CONFIRM_NS = 250_000_000


@dataclass(frozen=True)
class HudLaneTrafficPoint:
  track_id: int
  forward_m: float
  lateral_m: float
  lane_relation: str
  status: str
  lane_unit: float | None = None
  v_rel: float | None = None
  v_lead: float | None = None


@dataclass(frozen=True)
class HudLaneTrafficProjection:
  status: str
  reason: str
  model_time_ns: int = 0
  radar_scan_time_ns: int = 0
  tracks: tuple = ()


def _get(value, key, default=None):
  if isinstance(value, dict):
    return value.get(key, default)
  try:
    return getattr(value, key)
  except (AttributeError, TypeError):
    return default


def _finite(value):
  return type(value) in (int, float) and math.isfinite(value)


def _seq_item(seq, i):
  return seq[i]


def _line_snapshot(line):
  """Copy the capnp numeric arrays once per source frame, never per track."""
  xs, ys = _get(line, "x"), _get(line, "y")
  try:
    n = len(xs)
    if n < 2 or len(ys) != n:
      return None
    x = tuple(xs[i] for i in range(n))
    y = tuple(ys[i] for i in range(n))
  except (TypeError, IndexError, AttributeError):
    return None
  if not all(_finite(v) for v in x + y) or any(b <= a for a, b in zip(x, x[1:])):
    return None
  return x, y


def _at(line, x):
  if line is None:
    return None
  xs, ys = line
  if x < xs[0] or x > xs[-1]:
    return None
  lo, hi = 0, len(xs) - 1
  while hi - lo > 1:
    mid = (lo + hi) // 2
    if xs[mid] <= x:
      lo = mid
    else:
      hi = mid
  f = (x - xs[lo]) / (xs[hi] - xs[lo])
  return ys[lo] + f * (ys[hi] - ys[lo])


def _error_flags(errors):
  if errors is None:
    return False
  for key in ("canError", "radarFault", "wrongConfig", "radarUnavailableTemporary"):
    value = _get(errors, key, False)
    if type(value) is not bool:
      return None
    if value:
      return True
  return False


def _unknown(reason, model_time=0, scan_time=0):
  return HudLaneTrafficProjection("unknown", reason, model_time, scan_time)


def _source_times(model, live_tracks, *, now_ns, model_event_ns,
                  tracks_event_ns, model_valid, tracks_valid):
  """Shared time/validity gate for both the uncached and cached paths."""
  if not (type(now_ns) is int and now_ns > 0 and model_valid and tracks_valid):
    return None, _unknown("invalid-source")
  model_time = _get(model, "timestampEof", 0)
  if type(model_time) is not int or model_time <= 0:
    return None, _unknown("invalid-model-time")
  if (type(model_event_ns) is not int or model_event_ns <= 0
      or model_time > model_event_ns or model_event_ns > now_ns
      or now_ns - model_time > MODEL_TTL_NS):
    return None, _unknown("stale-model", model_time)
  scan_time = _get(live_tracks, "pv5FrontScanMonoTime", 0)
  if (type(tracks_event_ns) is not int or tracks_event_ns <= 0
      or tracks_event_ns > now_ns or now_ns - tracks_event_ns > RADAR_TTL_NS
      or type(scan_time) is not int or scan_time <= 0 or scan_time > tracks_event_ns
      or now_ns - scan_time > RADAR_TTL_NS):
    return None, _unknown("stale-or-unmeasured-radar", model_time,
                          scan_time if type(scan_time) is int else 0)
  if abs(scan_time - model_time) > MODEL_RADAR_SKEW_NS:
    return None, _unknown("radar-model-time-mismatch", model_time, scan_time)
  return (model_time, scan_time), None


def project_hud_lane_traffic(model, live_tracks, *, now_ns, model_event_ns,
                             tracks_event_ns, model_valid=True,
                             tracks_valid=True, suppress_outside_road=False):
  """Project fresh capnp ModelV2/liveTracks objects (dicts also work).

  Timestamps are monotonic ns from the subscription wrapper. Uses the original
  liveTracks.pv5FrontScanMonoTime. Never substitute publication/receive time.
  Relation may be ego/left_adjacent/right_adjacent/outside_road/unknown.
  """
  source_times, failure = _source_times(
    model, live_tracks, now_ns=now_ns, model_event_ns=model_event_ns,
    tracks_event_ns=tracks_event_ns, model_valid=model_valid,
    tracks_valid=tracks_valid)
  if failure is not None:
    return failure
  model_time, scan_time = source_times
  error = _error_flags(_get(live_tracks, "errors"))
  if error is None:
    return _unknown("invalid-radar-errors", model_time, scan_time)
  if error:
    return _unknown("radar-error", model_time, scan_time)

  try:
    lane_lines, probs, stds = (_get(model, "laneLines"), _get(model, "laneLineProbs"),
                               _get(model, "laneLineStds"))
    edges, edge_stds = _get(model, "roadEdges"), _get(model, "roadEdgeStds")
    points = _get(live_tracks, "points", ())
    if (len(lane_lines) != 4 or len(probs) != 4 or len(stds) != 4
        or len(edges) != 2 or len(edge_stds) != 2 or not hasattr(points, "__len__")):
      return _unknown("invalid-geometry-or-points", model_time, scan_time)
    lines = tuple(_line_snapshot(_seq_item(lane_lines, i)) for i in range(4))
    road_lines = tuple(_line_snapshot(_seq_item(edges, i)) for i in range(2))
    probabilities = tuple(_seq_item(probs, i) for i in range(4))
    deviations = tuple(_seq_item(stds, i) for i in range(4))
    edge_deviations = tuple(_seq_item(edge_stds, i) for i in range(2))
  except (TypeError, IndexError, AttributeError):
    return _unknown("invalid-geometry-or-points", model_time, scan_time)

  core_ok = all(_finite(probabilities[i]) and .75 <= probabilities[i] <= 1.
                and _finite(deviations[i]) and 0. <= deviations[i] <= .35 for i in (1, 2))
  edge_ok = tuple(_finite(edge_deviations[i]) and 0. <= edge_deviations[i] <= .4 for i in range(2))
  outer_ok = tuple(_finite(probabilities[i]) and .75 <= probabilities[i] <= 1.
                   and _finite(deviations[i]) and 0. <= deviations[i] <= .35 for i in (0, 3))
  left0, right0 = (_at(lines[1], 0.) if core_ok else None,
                   _at(lines[2], 0.) if core_ok else None)
  origin_ok = (left0 is not None and right0 is not None and left0 < 0. < right0
               and 2.6 <= right0 - left0 <= 4.8)
  # Snapshot each relevant capnp track field exactly once and group identity
  # before source filtering so duplicate IDs across radar sources are rejected.
  by_id = {}
  try:
    count = len(points)
    for i in range(count):
      p = points[i]
      measured, tid = _get(p, "measured"), _get(p, "trackId")
      source = str(_get(p, "radarSource", "")).rsplit(".", 1)[-1]
      x, radar_y = _get(p, "dRel"), _get(p, "yRel")
      row = (measured is True, source, x, radar_y, _get(p, "vRel"), _get(p, "vLead"))
      if type(tid) is int and 0 <= tid < 2**31:
        by_id.setdefault(tid, []).append(row)
  except (TypeError, IndexError, AttributeError):
    return _unknown("invalid-radar-points", model_time, scan_time)

  output = []
  geometry_ok = core_ok and origin_ok
  for tid, rows in by_id.items():
    if len(rows) != 1:  # duplicate identity, including a different source
      continue
    measured, source, forward, radar_y, speed, lead = rows[0]
    if not measured or source != "frontRadar":
      continue
    if not (_finite(forward) and MIN_RANGE_M <= forward <= MAX_RANGE_M and _finite(radar_y)):
      continue
    forward, lateral = float(forward), -float(radar_y)
    speed = speed if _finite(speed) else None
    lead = lead if _finite(lead) else None
    model_x, model_y = forward + RADAR_TO_MODEL_M, lateral
    road_l = _at(road_lines[0], model_x) if edge_ok[0] else None
    road_r = _at(road_lines[1], model_x) if edge_ok[1] else None
    left = _at(lines[1], model_x) if geometry_ok else None
    right = _at(lines[2], model_x) if geometry_ok else None
    if left is None or right is None or not 2.6 <= right-left <= 4.8:
      # Road edges can still exclude a return even when lane lines are weak.
      crossed = road_l is not None and road_r is not None and road_l >= road_r
      outside = not crossed and ((road_l is not None and lateral < road_l - BOUNDARY_BAND_M)
                                 or (road_r is not None and lateral > road_r + BOUNDARY_BAND_M))
      if not (outside and suppress_outside_road):
        output.append(HudLaneTrafficPoint(tid, forward, lateral, "outside_road" if outside else "unknown",
                                          "geometry-unavailable", None, speed, lead))
      continue
    outer_l = _at(lines[0], model_x) if outer_ok[0] else None
    outer_r = _at(lines[3], model_x) if outer_ok[1] else None
    if outer_l is not None and not 2.6 <= left-outer_l <= 4.8:
      outer_l = None
    if outer_r is not None and not 2.6 <= outer_r-right <= 4.8:
      outer_r = None
    left_conflict = road_l is not None and road_l >= left
    right_conflict = road_r is not None and road_r <= right
    road_crossed = road_l is not None and road_r is not None and road_l >= road_r
    relation, status, lane_unit = "unknown", "projected", None
    ambiguous = (road_crossed or min(abs(model_y-left), abs(model_y-right)) < BOUNDARY_BAND_M
      or (road_l is not None and abs(model_y-road_l) < BOUNDARY_BAND_M)
      or (road_r is not None and abs(model_y-road_r) < BOUNDARY_BAND_M)
      or (outer_l is not None and abs(model_y-outer_l) < BOUNDARY_BAND_M)
      or (outer_r is not None and abs(model_y-outer_r) < BOUNDARY_BAND_M))
    width = right-left
    if ambiguous:
      status = "ambiguous-boundary"
    elif left < model_y < right:
      if not left_conflict and not right_conflict:
        relation, lane_unit = "ego", (model_y-(left+right)*.5)/width
    elif model_y < left and outer_ok[0] and outer_l is not None and outer_l < model_y and not left_conflict:
      if road_l is not None and model_y < road_l:
        relation = "outside_road"
      elif road_l is None or model_y > road_l:
        relation = "left_adjacent"
        lane_unit = -.5 - (left-model_y)/(left-outer_l)
    elif model_y > right and outer_ok[1] and outer_r is not None and model_y < outer_r and not right_conflict:
      if road_r is not None and model_y > road_r:
        relation = "outside_road"
      elif road_r is None or model_y < road_r:
        relation = "right_adjacent"
        lane_unit = .5 + (model_y-right)/(outer_r-right)
    if relation == "unknown" and status == "projected":
      if ((road_l is not None and model_y < road_l and not left_conflict)
          or (road_r is not None and model_y > road_r and not right_conflict)):
        relation = "outside_road"
      elif ((model_y < left and outer_l is None) or
            (model_y > right and outer_r is None)):
        # A qualified core lane without its outer boundary cannot resolve an
        # adjacent-lane vehicle. Leave lane assignment unknown.
        status = "geometry-unavailable"
    if suppress_outside_road and relation == "outside_road":
      continue
    output.append(HudLaneTrafficPoint(tid, forward, lateral, relation, status, lane_unit, speed, lead))
  return HudLaneTrafficProjection("projected", "ok", model_time, scan_time, tuple(output))


@dataclass(frozen=True, slots=True)
class _Measurement:
  point: HudLaneTrafficPoint
  shown_y: float
  since_ns: int
  scans: int
  strong_ns: int
  moving: bool


class HudLaneTrafficCache:
  """One-entry immutable projection cache for repeated HUD refresh calls.

  A result is reused only while both source identities/stamps are unchanged and
  their time guards still pass. Invalid/stale input clears it immediately.
  """
  def __init__(self):
    self.reset()

  def reset(self):
    self._last_now_ns = None
    self._last_key = None
    self._last_projection = None
    self._track_history = {}
    self._hold_deadline = None

  @staticmethod
  def _key(model, live_tracks, model_event_ns, tracks_event_ns,
           model_valid, tracks_valid, suppress_outside_road):
    return (
      _get(model, "timestampEof"), _get(model, "frameId"),
      _get(live_tracks, "pv5FrontScanMonoTime"), model_event_ns,
      tracks_event_ns, bool(model_valid), bool(tracks_valid),
      bool(suppress_outside_road),
    )

  def project(self, model, live_tracks, *, now_ns, model_event_ns,
              tracks_event_ns, model_valid=True, tracks_valid=True,
              suppress_outside_road=False):
    if type(now_ns) is not int or now_ns <= 0:
      self.reset()
      return project_hud_lane_traffic(
        model, live_tracks, now_ns=now_ns, model_event_ns=model_event_ns,
        tracks_event_ns=tracks_event_ns, model_valid=model_valid,
        tracks_valid=tracks_valid, suppress_outside_road=suppress_outside_road)
    if self._last_now_ns is not None and now_ns < self._last_now_ns:
      self.reset()
    key = self._key(model, live_tracks, model_event_ns, tracks_event_ns,
                    model_valid, tracks_valid, suppress_outside_road)
    self._last_now_ns = now_ns
    if key == self._last_key and self._last_projection is not None:
      _, failure = _source_times(
        model, live_tracks, now_ns=now_ns, model_event_ns=model_event_ns,
        tracks_event_ns=tracks_event_ns, model_valid=model_valid,
        tracks_valid=tracks_valid)
      errors = _error_flags(_get(live_tracks, "errors"))
      if failure is not None or errors is not False:
        result = failure if failure is not None else _unknown(
          "invalid-radar-errors", self._last_projection.model_time_ns,
          self._last_projection.radar_scan_time_ns)
        self.reset()
        return result
      if self._hold_deadline is None or now_ns <= self._hold_deadline:
        return self._last_projection
      # A repeated refresh can expire a shape but must not count as a scan.

    result = project_hud_lane_traffic(
      model, live_tracks, now_ns=now_ns, model_event_ns=model_event_ns,
      tracks_event_ns=tracks_event_ns, model_valid=model_valid,
      tracks_valid=tracks_valid, suppress_outside_road=suppress_outside_road)
    if result.status == "projected":
      result = self._apply_track_continuity(result, now_ns)
      self._last_key, self._last_projection = key, result
    else:
      self.reset()
    return result

  def _apply_track_continuity(self, projection, now_ns):
    """Retain only the current measured scan. Never extrapolate a missing point."""
    scan = projection.radar_scan_time_ns
    model = projection.model_time_ns
    prior = self._last_projection
    dt = scan - prior.radar_scan_time_ns if prior else 0
    if not 0 <= dt <= RADAR_TTL_NS or (prior and model < prior.model_time_ns):
      self._track_history.clear()
    history, tracks = {}, []
    self._hold_deadline = None
    for point in projection.tracks:
      old = self._track_history.get(point.track_id)
      y = point.lateral_m
      # The front radar interface supplies vLead = vEgo + vRel (m/s).
      # Require sustained motion before using a car glyph without lane evidence.
      speed = point.v_lead
      moving = speed is not None and point.v_rel is not None and abs(speed) >= 12. / 3.6
      since, scans, strong = scan, int(moving), 0
      if old:
        raw = old.point
        dx = point.forward_m - raw.forward_m
        dy = y - raw.lateral_m
        seconds = dt * 1e-9
        # Reject recycled IDs, including jumps inconsistent with relative speed.
        speed_ok = point.v_rel is not None and raw.v_rel is not None
        if (abs(dx) > 1.5 + 45 * seconds or abs(dy) > .45 + 5 * seconds
            or (speed_ok and (abs(point.v_rel - raw.v_rel) > 3. or
                              abs(dx - point.v_rel * seconds) > .8 + 4 * seconds))):
          old = None
      if old:
        strong = old.strong_ns
        if (speed_ok and old.scans and speed is not None and raw.v_lead is not None
            and speed * raw.v_lead > 0 and abs(speed - raw.v_lead) <= 3.
            and (moving or (old.moving and abs(speed) >= 8. / 3.6))):
          since, scans = old.since_ns, old.scans + int(dt > 0)
        if abs(dy) <= .35:
          alpha = min(1., dt / 120_000_000.)
          shown = old.shown_y + alpha * (y - old.shown_y)
          y = min(y + .12, max(y - .12, shown))
      confirmed = scans >= 5 and scan - since >= MOTION_CONFIRM_NS
      relation, status = point.lane_relation, point.status
      if relation in ("ego", "left_adjacent", "right_adjacent"):
        # Neither a frozen model nor a frozen scan refreshes the evidence.
        strong = min(model, scan)
      elif relation == "unknown" and status in ("geometry-unavailable", "ambiguous-boundary"):
        if strong and now_ns <= strong + LANE_HOLD_NS:
          relation, status = "held_vehicle", "held-lane-loss"
          deadline = strong + LANE_HOLD_NS
          if self._hold_deadline is None or deadline < self._hold_deadline:
            self._hold_deadline = deadline
        elif confirmed and abs(y) <= 5.5:
          relation, status = "moving_vehicle", "continuous-radar"
      else:
        strong = 0
        since, scans, confirmed = scan, 0, False
      history[point.track_id] = _Measurement(point, y, since, scans, strong, confirmed)
      if status != point.status or y != point.lateral_m:
        point = HudLaneTrafficPoint(point.track_id, point.forward_m, y, relation,
                                    status, point.lane_unit, point.v_rel, point.v_lead)
      tracks.append(point)
    self._track_history = history
    return HudLaneTrafficProjection(projection.status, projection.reason, model, scan, tuple(tracks))
