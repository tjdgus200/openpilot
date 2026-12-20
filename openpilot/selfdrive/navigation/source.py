"""Bounded route ownership shared by the navigation bridges."""
import math

VEHICLE_INSTRUCTION_TTL_NS = 2_000_000_000
PHONE_GUIDANCE_TTL_NS = 6_000_000_000
PHONE_ROUTE_TTL_NS = 30_000_000_000


def fresh_navigation_stamp(stamp, now_ns, ttl_ns):
  return 0 < stamp <= now_ns and now_ns - stamp < ttl_ns


def vehicle_instruction_deadline(instruction, now):
  stamp = getattr(instruction, 'pv5VehicleMonoTime', 0)
  return stamp + VEHICLE_INSTRUCTION_TTL_NS if stamp and 0 <= int(now * 1e9) - stamp < VEHICLE_INSTRUCTION_TTL_NS else 0


def vehicle_route_status(route, instruction):
  """Whether either message claims OEM guidance, and whether the two claims agree."""
  vehicle_id = getattr(instruction, "pv5VehicleRouteId", 0)
  vehicle_route = getattr(route, "pv5VehicleGuidance", False)
  return bool(vehicle_route or vehicle_id), bool(vehicle_route and vehicle_id and vehicle_id == route.carrotRouteId)

MAX_ROUTE_POINTS = 4096


def coordinates(points):
  result = []
  for point in points:
    lat = float(point['latitude'] if isinstance(point, dict) else point.latitude)
    lon = float(point['longitude'] if isinstance(point, dict) else point.longitude)
    if not math.isfinite(lat) or not math.isfinite(lon) or abs(lat) > 85.05112878 or abs(lon) > 180:
      return ()
    result.append((lat, lon))
    if len(result) > MAX_ROUTE_POINTS:
      return ()
  return tuple(result)


class RouteSource:
  def __init__(self):
    self.mapbox = ()
    self.legacy = ()
    self.legacy_observation = ((), 0)
    self.legacy_guidance_stamp = 0
    self.legacy_guidance_seen_at = None
    self.selected = None
    self.external_was_active = False

  def set_legacy(self, route, stamp):
    self.legacy = route
    self.legacy_observation = (route, stamp)

  def select_automatic(self, external_active, v2, phone_turn, vehicle_key, mapbox_active, now_ns, legacy_destination_changed_ns):
    # Disconnect invalidates the old legacy route. A route-only sender can
    # still supply geometry without a separate GPS or guidance heartbeat.
    if self.external_was_active and not external_active:
      self.set_legacy((), 0)
    self.external_was_active = external_active

    phone_route = ()
    if v2 is not None:
      if self.legacy_guidance_seen_at:
        self.legacy_guidance_seen_at = 0
      route = v2.route
      if (not v2.off_route and not v2.vehicle.virtual_gps and route.present and len(route.polyline) >= 2
          and route.received_mono_time_ns > v2.route_cancelled_ns
          and fresh_navigation_stamp(route.received_mono_time_ns, now_ns, PHONE_ROUTE_TTL_NS)):
        phone_route = route.polyline
    else:
      route, stamp = self.legacy_observation
      if stamp != self.legacy_guidance_stamp:
        self.legacy_guidance_stamp = stamp
        self.legacy_guidance_seen_at = None
      if len(route) >= 2 and stamp >= legacy_destination_changed_ns:
        fresh_geometry = fresh_navigation_stamp(stamp, now_ns, PHONE_ROUTE_TTL_NS)
        seen_at = self.legacy_guidance_seen_at
        # Older apps may send the geometry only once. Real, uninterrupted
        # TBT can keep an already-matched route. Zero records an interruption
        # so a new turn cannot revive geometry from the previous guidance.
        if seen_at and (not phone_turn or now_ns - seen_at >= PHONE_GUIDANCE_TTL_NS):
          seen_at = 0
        if phone_turn and (seen_at or (seen_at is None and fresh_geometry)):
          seen_at = now_ns
        self.legacy_guidance_seen_at = seen_at
        if fresh_geometry or seen_at:
          phone_route = route

    if phone_turn or phone_route:
      session = ('v2', v2.session_id) if v2 is not None else ('legacy', legacy_destination_changed_ns)
      choice = ('external', phone_route, session)
    elif mapbox_active:
      choice = ('mapbox', self.mapbox)
    elif vehicle_key is not None:
      choice = ('vehicle', (), vehicle_key)
    else:
      choice = ('mapbox', ())
    return self._update_choice(choice)

  def select(self, external_active, v2=None, vehicle_navi_active=False, *, vehicle_key=None, mapbox_active=False):
    if v2 is not None:
      route = v2.route.polyline if v2.route.present and not v2.off_route else ()
      choice = ('external', tuple(route))
    elif external_active:
      choice = ('external', self.legacy)
    else:
      # A disconnected sender must provide its route again on reconnect.
      if self.external_was_active:
        self.set_legacy((), 0)
      if vehicle_key is not None and not mapbox_active and not self.mapbox:
        choice = ('vehicle', (), vehicle_key)
      elif vehicle_navi_active and not self.mapbox:
        choice = ('vehicle_navi', ())
      else:
        choice = ('mapbox', self.mapbox)
    self.external_was_active = external_active or v2 is not None
    return self._update_choice(choice)

  def _update_choice(self, choice):
    if choice == self.selected:
      return None
    self.selected = choice
    return [{'latitude': lat, 'longitude': lon} for lat, lon in choice[1]]
