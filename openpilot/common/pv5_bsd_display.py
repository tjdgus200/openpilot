"""Read-only early BSD deadline validation for the display transport."""
EARLY_MAX_AGE_NS = 65_000_000


def remaining_ns(car_state, stamp, now):
  if (type(stamp) is not int or not 0 < stamp <= now or now - stamp > EARLY_MAX_AGE_NS
      or not getattr(car_state, "canValid", False) or getattr(car_state, "canTimeout", True)):
    return 0, 0
  ends = (getattr(car_state, "pv5HudBsdLeftUntil", 0), getattr(car_state, "pv5HudBsdRightUntil", 0))
  return tuple(end - now if type(end) is int and now < end <= stamp + EARLY_MAX_AGE_NS else 0 for end in ends)


SIDE_MAX_AGE_NS = 150_000_000


def side_observation(cs, now_ns):
  """Read-only low-speed presence hint. Never represents a clear adjacent lane."""
  mask = getattr(cs, 'pv5SideObjectMask', 0)
  if type(mask) is not int or mask not in (1, 2, 3):
    return None
  stamp = getattr(cs, 'pv5SideObjectMonoTime', 0)
  speed = getattr(cs, 'vEgoRaw', None)
  if (type(stamp) is not int or type(now_ns) is not int or not 0 < stamp <= now_ns or now_ns - stamp >= SIDE_MAX_AGE_NS
      or getattr(cs, 'canValid', False) is not True or getattr(cs, 'canTimeout', True) is not False
      or getattr(cs, 'vehicleSensorsInvalid', False) or str(getattr(cs, 'gearShifter', '')) != 'drive'
      or type(speed) not in (float, int) or not 0. <= speed <= 1.5
      or getattr(cs, 'pv5OemBlindspotValid', False) is not True or getattr(cs, 'pv5OemBlindspotMonoTime', 0) != stamp):
    return None
  if cs.leftBlindspot or cs.pv5OemBlindspotLeft or getattr(cs, 'pv5OemLaneDepartureLeft', False):
    mask &= ~1
  if cs.rightBlindspot or cs.pv5OemBlindspotRight or getattr(cs, 'pv5OemLaneDepartureRight', False):
    mask &= ~2
  return (mask, SIDE_MAX_AGE_NS - (now_ns - stamp)) if mask else None
