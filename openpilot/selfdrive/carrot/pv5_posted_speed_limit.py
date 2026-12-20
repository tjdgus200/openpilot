from openpilot.selfdrive.carrot.carrot_navi_control import CarrotNaviControl, MAX_ROAD_LIMIT_KPH
from openpilot.selfdrive.carrot.carrot_man_input import get_fresh_carrot_man


POSTED_SPEED_LIMIT_TTL_NS = 3_000_000_000
NO_POSTED_SPEED_LIMIT = (0, 0)


def legacy_posted_speed_limit_kph(value) -> int | None:
  """Decode the posted limit in a legacy navigation road-guidance packet."""
  if isinstance(value, str) and len(value) <= 5 and value.isascii() and value.isdecimal():
    value = int(value)
  if type(value) is float and value.is_integer():
    value = int(value)
  if type(value) is not int:
    return None
  if value > MAX_ROAD_LIMIT_KPH:
    value, remainder = divmod(value - 20, 10)
    if remainder:
      return None
  return value if 10 <= value <= MAX_ROAD_LIMIT_KPH else None


def fresh_posted_speed_limit(kph: int, received_ns: int, now_ns: int) -> bool:
  return (
    type(kph) is int and 10 <= kph <= MAX_ROAD_LIMIT_KPH
    and type(received_ns) is int and 0 < received_ns <= now_ns
    and now_ns - received_ns < POSTED_SPEED_LIMIT_TTL_NS
  )


def select_posted_speed_limit(navi: CarrotNaviControl | None,
                              legacy: tuple[int, int], now_ns: int) -> tuple[int, int]:
  if navi is not None:
    if (navi.off_route or not navi.vehicle.present or navi.vehicle.virtual_gps
        or navi.speed.road_limit_kph is None):
      return NO_POSTED_SPEED_LIMIT
    vehicle_ns = navi.vehicle.received_mono_time_ns
    if not 0 < vehicle_ns <= now_ns or navi.speed.received_mono_time_ns > now_ns:
      return NO_POSTED_SPEED_LIMIT
    kph, received_ns = navi.speed.road_limit_kph, min(vehicle_ns, navi.speed.received_mono_time_ns)
  else:
    kph, received_ns = legacy
  return (kph, received_ns) if fresh_posted_speed_limit(kph, received_ns, now_ns) else NO_POSTED_SPEED_LIMIT


def current_posted_speed_limit_kph(sm, now_ns: int) -> int | None:
  """Read the common display/button value. The caller gates use to the real PV5."""
  message = get_fresh_carrot_man(sm, now_ns * 1e-9)
  if message is None:
    return None
  kph = getattr(message, "postedSpeedLimitKph", 0)
  received_ns = getattr(message, "postedSpeedLimitMonoTime", 0)
  return kph if fresh_posted_speed_limit(kph, received_ns, now_ns) else None
