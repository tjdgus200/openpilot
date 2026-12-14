"""Route-relative map pose and progress tracking."""
import numpy as np

MAX_LATITUDE = 85.05112878


def route_coordinates(route) -> np.ndarray:
  """A navRoute message as (longitude, latitude) rows."""
  return np.array([(c.longitude, c.latitude) for c in route.coordinates], dtype=np.float64).reshape((-1, 2))


# Training renders the map on the route rather than at the measured position:
# the ego is projected onto the route, the frame is centered there and headed along the route's tangent.
PROJECTION_WINDOW = (-30.0, 100.0)  # meters around the previous progress to search; a loop cannot capture the ego
HEADING_HALF_WINDOW = 50.0  # meters; the heading is the chord of the route this far behind and ahead
ALIGN_WINDOW = (-30.0, 260.0)  # KR v8 MapCarHeading=2 route window
ALIGN_AHEAD = 10.0  # rotate the first 10 m to the map/car heading


def cumulative_distance(route: np.ndarray) -> np.ndarray:
  """Haversine meters along [(longitude, latitude), ...]."""
  points = np.radians(route)
  (lon1, lat1), (lon2, lat2) = points[:-1].T, points[1:].T
  h = np.sin((lat2 - lat1) / 2) ** 2 + np.cos(lat1) * np.cos(lat2) * np.sin((lon2 - lon1) / 2) ** 2
  return np.r_[0.0, np.cumsum(2 * 6371008.8 * np.arctan2(np.sqrt(h), np.sqrt(1 - h)))]


class RouteTracker:
  """Progress of the ego along a route, in meters, and the map pose at that progress."""

  def __init__(self, route: np.ndarray):
    self.route = np.array(route, dtype=np.float64, copy=True).reshape((-1, 2))
    self.route.flags.writeable = False
    self.distance = cumulative_distance(self.route) if len(self.route) >= 2 else np.zeros(len(self.route))
    self.origin = self.route[0] if len(self.route) else np.zeros(2)
    self.scale = np.array([111320.0 * np.cos(np.radians(self.origin[1])), 110540.0])
    self.path = (self.route - self.origin) * self.scale
    self.progress = -np.inf  # the first fix may land anywhere on the route
    self.center = 0.0  # accepted map centre, including GPS-time advance

  def project(self, longitude: float, latitude: float) -> float:
    """Advance to the nearest spot on the route within the window ahead of the previous progress."""
    if len(self.route) < 2:
      raise ValueError("Route needs at least two coordinates")
    path, point = self.path, (np.array([longitude, latitude]) - self.origin) * self.scale
    near = np.flatnonzero((self.distance[1:] >= self.progress + PROJECTION_WINDOW[0]) & (self.distance[:-1] <= self.progress + PROJECTION_WINDOW[1]))
    if not len(near):
      near = np.arange(len(path) - 1)
    a, ab = path[near], path[near + 1] - path[near]
    along = np.clip(((point - a) * ab).sum(axis=1) / np.maximum((ab * ab).sum(axis=1), 1e-12), 0, 1)
    best = int(((a + along[:, None] * ab - point) ** 2).sum(axis=1).argmin())
    segment = near[best]
    self.progress = max(self.progress, self.distance[segment] + along[best] * (self.distance[segment + 1] - self.distance[segment]))
    return self.progress

  def _point_at(self, distance: float) -> np.ndarray:
    distance = float(np.clip(distance, 0., self.distance[-1]))
    return np.array([np.interp(distance, self.distance, self.route[:, axis]) for axis in (0, 1)])

  def aligned_window(self, center: float, bearing: float) -> np.ndarray:
    """KR v8 MapCarHeading=2: clip [-30,+260] m and rotate the first 10 m to bearing."""
    if len(self.route) < 2 or not np.isfinite(center):
      return np.empty((0, 2), dtype=np.float64)
    end = float(self.distance[-1])
    center = float(np.clip(center, 0., end))
    start, stop = max(0., center + ALIGN_WINDOW[0]), min(end, center + ALIGN_WINDOW[1])
    distances = np.r_[start, self.distance[(self.distance > start) & (self.distance < stop)], stop]
    origin = self._point_at(center)
    points = np.column_stack([np.interp(distances, self.distance, self.route[:, axis]) for axis in (0, 1)])
    scale = np.array([111320.0 * np.cos(np.radians(origin[1])), 110540.0])
    local = (points - origin) * scale
    ahead = (self._point_at(min(center + ALIGN_AHEAD, end)) - origin) * scale
    if np.isfinite(bearing) and np.hypot(*ahead) >= 1.:
      turn = np.radians(bearing - np.degrees(np.arctan2(ahead[0], ahead[1])))
      sin, cos = np.sin(turn), np.cos(turn)
      local = np.column_stack((local[:, 0] * cos + local[:, 1] * sin,
                               -local[:, 0] * sin + local[:, 1] * cos))
    return origin + local / scale

  def pose(self, progress: float) -> tuple[float, float, float]:
    """(longitude, latitude, bearing) on the route at a progress, headed along the +-50m chord."""
    ends = np.clip([progress - HEADING_HALF_WINDOW, progress, progress + HEADING_HALF_WINDOW], 0, self.distance[-1])
    (lon0, lon, lon1), (lat0, lat, lat1) = (np.interp(ends, self.distance, self.route[:, axis]) for axis in (0, 1))
    bearing = np.degrees(np.arctan2((lon1 - lon0) * np.cos(np.radians(lat0)), lat1 - lat0)) % 360
    return float(lon), float(lat), float(bearing)

  def snap(self, longitude: float, latitude: float) -> tuple[float, float, float]:
    return self.pose(self.project(longitude, latitude))

  def update_pose(self, longitude: float, latitude: float, advance: float = 0., max_distance: float = 50.) -> tuple[float, float, float] | None:
    """Commit progress only when the resulting map pose passes the distance gate."""
    previous = self.progress
    try:
      pose = self.pose(self.project(longitude, latitude) + advance)
      lon, lat, _ = pose
      distance = np.hypot((lon - longitude) * 111320 * np.cos(np.radians(lat)), (lat - latitude) * 110540)
      if not np.isfinite(distance) or distance > max_distance:
        self.progress = previous
        return None
      self.center = float(np.clip(self.progress + advance, 0., self.distance[-1]))
      return pose
    except Exception:
      self.progress = previous
      raise
