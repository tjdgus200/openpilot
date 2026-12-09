"""Display-only navigation state from the existing Carrot feeds."""
from dataclasses import dataclass
import math

import numpy as np

from openpilot.selfdrive.carrot.navigation_turns import nav_type_mapping
from openpilot.selfdrive.navigation.helpers import navigation_position
from openpilot.selfdrive.navigation.renderer import EARTH_CIRCUMFERENCE, mercator, nearest_distance
from openpilot.selfdrive.navigation.source import coordinates, vehicle_instruction_deadline, vehicle_route_status

ROUTE_DISTANCE_LIMIT = 50.0  # matches the existing navigation map pose gate
VIEW_HEIGHT_METERS = 380.0

TURN_ARROWS = {"left": "↰", "sharp left": "↰", "slight left": "↖", "right": "↱",
               "sharp right": "↱", "slight right": "↗", "straight": "↑", "uturn": "↶"}
TURN_LABELS = {"left": "좌회전", "sharp left": "급좌회전", "slight left": "좌측 방향",
               "right": "우회전", "sharp right": "급우회전", "slight right": "우측 방향",
               "straight": "직진", "uturn": "유턴"}


def _fresh(sm, service, now, ttl):
  return sm.seen[service] and sm.valid[service] and 0 <= now - sm.recv_time[service] < ttl


def _item_fresh(item, now, ttl):
  timestamp = item.meta.receivedMonoTimeNanos / 1e9
  return item.meta.present and timestamp > 0 and 0 <= now - timestamp < ttl


def _distance(meters):
  if not math.isfinite(meters) or meters < 0:
    return ""
  return f"{meters / 1000:.1f} km" if meters >= 1000 else f"{meters:.0f} m"


@dataclass(frozen=True)
class Guidance:
  title: str
  distance: str
  arrow: str = ""


@dataclass(frozen=True)
class NavigationDisplay:
  guidance: Guidance | None
  status: str
  source: str
  lines: tuple[tuple[float, float, float, float], ...]
  marker: tuple[float, float, float] | None
  map_pose: tuple[tuple[float, float], float] | None = None


def _legacy_guidance(instruction):
  if instruction is None:
    return None
  turn_type, modifier = instruction.maneuverType, instruction.maneuverModifier
  arrow = "" if turn_type in ("", "invalid", "arrive", "notification") else TURN_ARROWS.get(modifier, "")
  title = instruction.maneuverPrimaryText or ("목적지 도착" if turn_type == "arrive" else TURN_LABELS.get(modifier, "") if arrow else "")
  return Guidance(title[:96], _distance(instruction.maneuverDistance), arrow) if title else None


def live_naver(sm, now):
  nav = sm["carrotNavi"] if _fresh(sm, "carrotNavi", now, 2.) else None
  return nav if nav is not None and nav.schemaVersion == 1 and nav.connected else None


def _phone_cancelled_at(status):
  if status.meta.present and (not status.guidanceActive or not status.routePresent):
    return status.meta.receivedMonoTimeNanos
  return 0


def naver_guidance(nav, now, cancelled_ns=0):
  status = nav.navigationStatus
  item = nav.guidanceCurrent
  if (getattr(getattr(nav, "vehicle", None), "virtualGps", False)
      or (status.meta.present and status.offRoute) or not _item_fresh(item, now, 6.)
      or item.meta.receivedMonoTimeNanos <= max(cancelled_ns, _phone_cancelled_at(status))):
    return None
  turn_type, modifier, _ = nav_type_mapping.get(item.turnType, ("", "", None))
  arrow = TURN_ARROWS.get(modifier, "") if turn_type not in ("", "arrive", "notification") else ""
  title = item.mainText or item.roadName or ("목적지 도착" if turn_type == "arrive" else TURN_LABELS.get(modifier, ""))
  return Guidance(title[:96], _distance(item.distanceM), arrow) if title else None


def _route_instruction(sm, now):
  instruction = sm["navInstructionCarrot"] if _fresh(sm, "navInstructionCarrot", now, 2.) else None
  route = sm["navRoute"] if sm.seen["navRoute"] else None
  vehicle_claimed, vehicle_paired = vehicle_route_status(route, instruction)
  vehicle_current = vehicle_paired and sm.valid["navRoute"] and vehicle_instruction_deadline(instruction, now)
  return route, instruction, vehicle_claimed, vehicle_current


def vehicle_guidance(sm, now):
  _, instruction, _, vehicle_current = _route_instruction(sm, now)
  return _legacy_guidance(instruction) if vehicle_current else None


class NavigationDisplayState:
  def __init__(self):
    self.clear_route()
    self._phone_session = None
    self._phone_cancelled_ns = 0
    self._merged_phone_boundary_ns = 0
    self._phone_status_active = None

  def clear_route(self):
    self.route_key = None
    self.route = np.empty((0, 2))

  def observe_phone(self, nav):
    session = nav.sessionId if nav is not None else None
    switched = self._phone_session is not None and self._phone_session != session
    if session != self._phone_session:
      self._phone_session = session
      self._phone_cancelled_ns = self._merged_phone_boundary_ns = 0
      self._phone_status_active = None
    if nav is not None:
      status = nav.navigationStatus
      cancelled_ns = _phone_cancelled_at(status)
      self._phone_cancelled_ns = max(self._phone_cancelled_ns, cancelled_ns)
      if status.meta.present:
        # Track actual cancellations and session changes for the merged route.
        # Idle status heartbeats do not invalidate an already selected route.
        had_phone_items = nav.route.meta.present or nav.guidanceCurrent.meta.present
        cancellation = cancelled_ns and (self._phone_status_active is True or self._phone_status_active is None and had_phone_items)
        if switched or cancellation:
          self._merged_phone_boundary_ns = max(self._merged_phone_boundary_ns, status.meta.receivedMonoTimeNanos)
        self._phone_status_active = not cancelled_ns
    return self._phone_cancelled_ns

  def sample(self, sm, now, width, height):
    nav = live_naver(sm, now)
    route_key, points, off_route = None, (), False
    guidance = None
    phone_cancelled_ns = self.observe_phone(nav)
    route, instruction, vehicle_claimed, vehicle_current = _route_instruction(sm, now)
    if nav is not None and not vehicle_current:
      status = nav.navigationStatus
      off_route = status.meta.present and status.offRoute
      if not getattr(getattr(nav, 'vehicle', None), 'virtualGps', False):
        guidance = naver_guidance(nav, now, phone_cancelled_ns)
        if (not off_route and _item_fresh(nav.route, now, 30.)
            and nav.route.meta.receivedMonoTimeNanos > phone_cancelled_ns):
          route_key = ("naver", nav.sessionId, nav.route.meta.sequence)
          points = nav.route.polyline
    source = "휴대폰 내비" if nav is not None else "Carrot 내비"
    if vehicle_current:
      guidance = _legacy_guidance(instruction)
      source = "순정 내비"
    elif guidance is None and not points and not off_route:
      if vehicle_claimed:
        if nav is None:
          source = "순정 내비"
      elif instruction is not None:
        # The bridge stamps a generation when it changes selections. A
        # heartbeat for an older generation cannot restore a phone route.
        merged_id = route.carrotRouteId if _fresh(sm, "navRoute", now, 5.) else 0
        if not self._merged_phone_boundary_ns or merged_id > self._merged_phone_boundary_ns:
          guidance = _legacy_guidance(instruction)
          if merged_id:
            route_key = ("carrot", merged_id)
            points = route.coordinates
          if guidance is not None or points:
            source = "Carrot 내비"

    if route_key != self.route_key:
      self.route_key = route_key
      # The existing bridge validates and bounds path points. Mercator data is
      # cached by session and geometry sequence, independent of heartbeats.
      lon_lat = [(lon, lat) for lat, lon in coordinates(points)]
      self.route = mercator(np.array(lon_lat, dtype=float)) if len(set(lon_lat)) > 1 else np.empty((0, 2))

    position = navigation_position(sm)
    has_route = len(self.route) >= 2
    lines, marker, map_pose = (), None, None
    if position is not None:
      marker = (width * .5, height * .64, position.bearing)
      horizontal_scale = EARTH_CIRCUMFERENCE * math.cos(math.radians(position.latitude))
      origin = mercator(np.array([[position.longitude, position.latitude]]))[0]
      map_pose = tuple(origin), horizontal_scale / VIEW_HEIGHT_METERS
      if has_route:
        relative = self.route - origin
        relative[:, 0] = (relative[:, 0] + .5) % 1. - .5
        relative *= horizontal_scale
        off_route = off_route or nearest_distance(np.zeros(2), relative[:-1], relative[1:]) > ROUTE_DISTANCE_LIMIT
        if not off_route:
          lines = self._screen_segments(relative * (height / VIEW_HEIGHT_METERS) + marker[:2], width, height)
    elif has_route:
      # Route overview when no current fix is available. Retain the supplied
      # geometry but omit the vehicle marker.
      relative = self.route - self.route[0]
      relative[:, 0] = (relative[:, 0] + .5) % 1. - .5
      extent = np.ptp(relative, axis=0)
      scale = min(width * .72 / max(extent[0], 1e-9), height * .58 / max(extent[1], 1e-9))
      center = (relative.min(axis=0) + relative.max(axis=0)) * .5
      lines = self._screen_segments((relative - center) * scale + [width * .5, height * .58], width, height)

    if off_route:
      return NavigationDisplay(None, "경로 이탈 · 새 경로 대기", source, (), marker, map_pose)
    if has_route:
      status = "경로선만 표시" if position is not None else "현재 위치 없음 · 경로 전체 보기"
    elif guidance is not None:
      status = "회전 안내만 수신" if position is not None else "회전 안내만 수신 · 현재 위치 없음"
    else:
      status = "경로 안내 없음" if position is not None else "경로 및 현재 위치 수신 대기"
    return NavigationDisplay(guidance, status, source, lines, marker, map_pose)

  @staticmethod
  def _screen_segments(points, width, height):
    starts, ends = points[:-1], points[1:]
    visible = ((np.maximum(starts, ends) >= -8) & (np.minimum(starts, ends) <= [width + 8, height + 8])).all(axis=1)
    visible &= (np.abs(ends - starts) >= .5).any(axis=1)
    return tuple(map(tuple, np.column_stack((starts[visible], ends[visible])).tolist()))
