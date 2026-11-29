"""Classify the appearance of current model lane geometry for PV5 displays."""
import time

MAX_DISPLAY_AGE_NS = 250_000_000
UNKNOWN_CODES = (-1, -1)
# UNetMultiLane class ID to the existing display palette and pattern codes.
# Compound markings share one model polyline. Mixed paint has no single color.
_PAINT_CODES = (-1, 11, 10, 21, 20, 11, 21, 20, -1, 12, 12)


def _display_code(kind):
  return _PAINT_CODES[kind] if type(kind) is int and 0 <= kind < len(_PAINT_CODES) else -1


def pv5_lane_display_codes(sm, *, now_ns=None):
  """None selects the legacy display. An empty tuple suppresses stale geometry."""
  try:
    cp = sm['carParams']
  except (KeyError, TypeError, AttributeError):
    return None
  if getattr(cp, 'carFingerprint', '') != 'KIA_PV5' or getattr(cp, 'notCar', True):
    return None
  now = time.monotonic_ns() if now_ns is None else now_ns
  try:
    event_time = sm.logMonoTime['modelV2']
    if (not sm.valid['carParams'] or not sm.valid['modelV2'] or not sm.alive['modelV2']
        or event_time <= 0 or not 0 <= now - event_time <= MAX_DISPLAY_AGE_NS):
      return ()
  except (KeyError, AttributeError, TypeError, ValueError):
    return ()
  try:
    meta = sm['modelV2'].meta
    stamp = meta.pv5LaneColorMonoTime
    if stamp <= 0:
      return UNKNOWN_CODES
    # Comma camera SOF uses BOOTTIME. The paired HUD maps that clock from
    # the snapshot seal onto its local monotonic clock. Old senders lack it.
    if hasattr(sm, 'source_boot_offset_ns'):
      if sm.source_boot_offset_ns is None:
        return UNKNOWN_CODES
      camera_now = now + sm.source_boot_offset_ns
    else:
      camera_now = time.clock_gettime_ns(time.CLOCK_BOOTTIME) if hasattr(time, 'CLOCK_BOOTTIME') else now
    if not 0 <= camera_now - stamp <= MAX_DISPLAY_AGE_NS:
      return UNKNOWN_CODES
    return _display_code(meta.pv5LaneColorLeft), _display_code(meta.pv5LaneColorRight)
  except (KeyError, AttributeError, TypeError, ValueError):
    return UNKNOWN_CODES
