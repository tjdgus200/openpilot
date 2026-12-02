"""Read-only early BSD deadline validation for the display transport."""
EARLY_MAX_AGE_NS = 65_000_000


def remaining_ns(car_state, stamp, now):
  if (type(stamp) is not int or not 0 < stamp <= now or now - stamp > EARLY_MAX_AGE_NS
      or not getattr(car_state, "canValid", False) or getattr(car_state, "canTimeout", True)):
    return 0, 0
  ends = (getattr(car_state, "pv5HudBsdLeftUntil", 0), getattr(car_state, "pv5HudBsdRightUntil", 0))
  return tuple(end - now if type(end) is int and now < end <= stamp + EARLY_MAX_AGE_NS else 0 for end in ends)
