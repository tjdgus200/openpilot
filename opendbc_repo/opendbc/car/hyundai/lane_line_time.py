"""Timing for original OEM lane observations."""

import time

PV5_LANE_MARKING_MAX_AGE_NS = 250_000_000
PV5_CLUSTER_DASHED = 8
PV5_CLUSTER_SOLID_DISPLAY = 2


def boot_time_ns():
  """AGNOS timestamps both incoming CAN and camera exposure in CLOCK_BOOTTIME."""
  if hasattr(time, 'CLOCK_BOOTTIME'):
    return time.clock_gettime_ns(time.CLOCK_BOOTTIME)
  return time.monotonic_ns()


def lane_line_time(parsers, selected):
  if selected is None:
    return 0
  for parser in parsers:
    if parser is None:
      continue
    for name in ('CAM_0x2a4', 'CAM_0x362'):
      if parser.vl.get(name) is selected:
        stamps = parser.ts_nanos.get(name, {})
        return min((stamps.get(key, 0) for key in
                    ('LEFT_LANE_TYPE', 'RIGHT_LANE_TYPE', 'LEFT_LANE_COLOR', 'RIGHT_LANE_COLOR')), default=0)
  return 0
