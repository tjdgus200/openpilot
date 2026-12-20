"""Timing for original OEM lane observations."""

import time

PV5_LANE_MARKING_MAX_AGE_NS = 250_000_000


def boot_time_ns():
  """AGNOS timestamps both incoming CAN and camera exposure in CLOCK_BOOTTIME."""
  if hasattr(time, 'CLOCK_BOOTTIME'):
    return time.clock_gettime_ns(time.CLOCK_BOOTTIME)
  return time.monotonic_ns()


def stock_camera_template_stamp(parser, addr, template, now_ns):
  """Return the accepted OEM camera frame time, or zero for stale or ambiguous data."""
  if parser is None or now_ns is None or template is None or template is not parser.vl.get(addr):
    return 0
  state = parser.message_states.get(addr)
  if (state is None or not state.timestamps or state.ignore_checksum or state.ignore_counter or state.counter_fail
      or len(parser.dat.get(addr, b"")) != 32):
    return 0
  stamp = state.timestamps[-1]
  if (state.last_invalid_nanos < stamp <= parser._last_update_nanos
      and 0 <= now_ns - stamp <= PV5_LANE_MARKING_MAX_AGE_NS
      and stamp == max(state.timestamps) and state.timestamps.count(stamp) == 1):
    return stamp
  return 0


_PV5_DISPLAY_PATTERN = {2: 1, 8: 0}  # Original 0x161 to neutral solid/dashed. Paint color is unknown.


def publish_pv5_display_marking(ret, camera_parser, template):
  if template is None or not ret.canValid or ret.canTimeout:
    return
  boot_now = boot_time_ns()
  stamp = stock_camera_template_stamp(camera_parser, 0x161, template, boot_now)
  if stamp:
    marking = ret.pv5LaneMarking
    marking.displayMonoTime = time.monotonic_ns() - (boot_now - stamp)
    marking.leftDisplayCode = _PV5_DISPLAY_PATTERN.get(template['LANELINE_LEFT'], -1)
    marking.rightDisplayCode = _PV5_DISPLAY_PATTERN.get(template['LANELINE_RIGHT'], -1)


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
