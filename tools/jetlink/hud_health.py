"""Jetson-local temperature/module power; never substitute vehicle statistics."""
import math
import os
import time
from dataclasses import replace
from pathlib import Path

from host_health import STATUS
from hud_protocol import offroad_park_display
from hud_navi import MAP_KEY
from openpilot.common.hud_driving_feedback import LANE_CENTER_STATUS
from openpilot.common.jetlink_status import _fresh
from openpilot.common.performance_diagnostics import ENABLED as PERF_DIAGNOSTICS
from openpilot.common.pv5_parked_dashcam import FRESH_NS as PARKED_FRESH_NS
from openpilot.common.pv5_lane_departure_alert import OEM_LDW_BSD_CRITICAL_ALERT
from cluster_battery import (CAN_MAX_AGE_S, CAN_SOC_FIELDS, CAN_WIRE_KEY, COOLANT_TEMP_B_FIELD, DRIVE_TEMP_FIELD,
                             PASSIVE_CAN_SCALARS, PV5_CAN_CLIMATE_POWER_FIELDS, ChargeSession, PV5_CAN_REGEN_LIMIT_FIELD, PV5_CAN_SOC_FIELD,
                             StationaryBatteryView, finite_number, format_pack_power_kw, remote_panel, valid_value)
from cluster_config import (MAX_SPEED_KPH, CLUSTER_SCREEN_MODE_BATTERY, CLUSTER_SCREEN_MODE_DEBUG_GRAPH,
                            CLUSTER_SCREEN_MODE_FULLSCREEN_3D, CLUSTER_SCREEN_MODE_NAV_DRIVE, CLUSTER_SCREEN_MODE_PV5_AR, CLUSTER_SCREEN_MODE_YOLO)
from cluster_display import display_speed, format_trip_distance
from cluster_models import TripReportState
from cluster_nav_drive import pv5_tire_reading
from cluster_radar_roles import CUT_IN_AGE_NS, RADAR_AGE_NS
from cluster_renderer import (ClusterUiRenderer, DESIGN_WIDTH, DESIGN_HEIGHT, OPENPILOT_FONT_DIR,
                              TOP_STATUS_CENTER_Y,
                              NAVI_LIVE_PANEL_X, NAVI_LIVE_PANEL_W,
                              SIDE_GAUGE_LEFT_CENTER_X, SIDE_GAUGE_COLUMN_GAP, SIDE_GAUGE_BOTTOM,
                              SPEED_VALUE_CENTER_X, SPEED_VALUE_CENTER_Y, SPEED_VALUE_FONT_SIZE,
                              TPMS_STATUS_CAR_CENTER_Y, TPMS_STATUS_CENTER_X, TPMS_STATUS_ICON_H, TPMS_STATUS_ICON_W,
                              WHITE, rl, rl_color)
from cluster_trip_report import TripSocHistory

NORMAL = (100, 225, 170)
WARNING = (255, 205, 70)
TELEMETRY_ORANGE = (255, 165, 60)
ERROR = (255, 90, 90)
UNKNOWN = (190, 190, 190)
BSD_RED = (255, 30, 30)
LANE_DEPARTURE_AMBER = (255, 150, 30)


CAN_DISPLAY_MISSES = 5
# A display grace period only for missing slow readings. Count from measurement, independent of HUD rate.
CAN_SLOW_DISPLAY_MAX_S = 2.5
CAN_SLOW_SCALARS = frozenset((*(name for name, _ in CAN_SOC_FIELDS), PV5_CAN_REGEN_LIMIT_FIELD,
                              'coolant_inlet_c', COOLANT_TEMP_B_FIELD))


class CanBatteryDisplayHold:
  """Bridge missing CAN readings only in the copy passed to the painter."""
  # A partial sweep cannot be combined with the previous sweep's extrema.
  SWEEPS = (('cell_voltages_v', 'cell_delta_mv'), ('module_temps_c', 'max_temp_c', 'min_temp_c'))

  def __init__(self):
    self.last_packet = None
    self.saved = {}

  def update(self, panel, snapshot, now):
    received, record = snapshot
    new_packet = received != self.last_packet
    self.last_packet = received
    wire = record.get('battery_hud')
    wire = wire if isinstance(wire, dict) else {}
    fields = wire.get('fields')
    fields = fields if isinstance(fields, dict) else {}
    current = {key: (value, age) for key, value, age in panel.fields}
    # The two climate loads must always refer to the same 0x090 frame.
    # Never fill a missing component from the preceding packet.
    # A missing or invalid B13 must also clear the drivetrain reading immediately.
    eligible = current.keys() & (PASSIVE_CAN_SCALARS - PV5_CAN_CLIMATE_POWER_FIELDS)
    eligible.discard(DRIVE_TEMP_FIELD)
    if panel.coolant_inlet_from_can:
      eligible.add('coolant_inlet_c')
    if new_packet:
      # Only fast readings have a packet budget. Slow readings expire by age alone.
      for key in eligible:
        value, age = current[key]
        self.saved[key] = (value, now - age, None if key in CAN_SLOW_SCALARS else 0)

    for group, source in zip(self.SWEEPS, (panel.can_cell_voltages_v, panel.can_module_temps_c), strict=True):
      if source is not None and all(key in current for key in group):
        if new_packet:
          # Expire the entire sweep together, including its derived extrema.
          oldest = now - max(current[key][1] for key in group)
          for key in group:
            self.saved[key] = (current[key][0], oldest, None)
        eligible.update(group)
      elif any(key in fields for key in group):
        for key in group:
          self.saved.pop(key, None)

    held = []
    for key in tuple(self.saved):
      if key in eligible:
        continue
      value, sampled, misses = self.saved[key]
      age = now - sampled
      if misses is None:
        expired = not 0 <= age <= CAN_SLOW_DISPLAY_MAX_S
      else:
        misses += int(new_packet)
        expired = misses > CAN_DISPLAY_MISSES or not 0 <= age <= CAN_MAX_AGE_S
      bucket = wire.get(CAN_WIRE_KEY.get(key, 'fields'))
      # Reject explicit invalid/expired samples immediately, even on a redraw.
      if (isinstance(bucket, dict) and key in bucket) or expired:
        del self.saved[key]
        continue
      if new_packet and misses is not None:
        self.saved[key] = (value, sampled, misses)
      held.append((key, value, age))
    if not held:
      return panel
    # Only display fields. Never synthesize a sample timestamp or a charging observation.
    return replace(panel, fields=panel.fields + tuple(held), status=panel.status if panel.fields else 'held')


class CanSpeedDisplayHold:
  """Keep only the last speed digits during brief gaps in an otherwise live HUD stream."""
  def __init__(self):
    self.last_packet = None
    self.speed = None
    self.misses = 0
    self.sample_time = 0.

  def update(self, state, snapshot, now, current):
    received, record = snapshot
    if current:
      speed = getattr(state, 'display_speed_kph', None)
      if speed is None:
        speed = getattr(state, 'speed_kph', None)
      self.speed = speed if finite_number(speed) and 0 <= speed <= MAX_SPEED_KPH else None
      self.sample_time = received - (record['sent'] - record['received']['carState'])
      self.last_packet = received
      self.misses = 0
      return None

    if self.speed is None:
      return None
    if received != self.last_packet:
      self.last_packet = received
      self.misses += 1
    if self.misses > CAN_DISPLAY_MISSES or not 0 <= now - self.sample_time <= .3:
      self.speed = None
    return self.speed


class TripSocUsage:
  """One initial SOC per Jetson HUD session; no samples, timer or disk writes."""
  def __init__(self):
    self.initial = None

  def update(self, data, fresh_vehicle):
    value = data.value(PV5_CAN_SOC_FIELD)
    if not fresh_vehicle or not valid_value(PV5_CAN_SOC_FIELD, value):
      return None
    if self.initial is None:
      self.initial = value
    return round(self.initial - value, 1)


def trip_soc_label(used, language):
  if used is None:
    return '사용 --%' if language == 'ko' else 'Used --%'
  if language == 'ko':
    return f"{'사용' if used >= 0 else '증가'} {abs(used):.1f}%"
  return f"{'Used' if used >= 0 else 'Gain'} {abs(used):.1f}%"


def _bsd_corner_mesh(cx, cy, start, edge_width):
  # Square outside, rounded inside. Fan triangles share edges, so a single
  # translucent layer never darkens itself through overlapping primitives.
  radius = 72
  end = start + 90
  def outer(angle):
    return (cx + radius * round(math.cos(math.radians(angle))),
            cy + radius * round(math.sin(math.radians(angle))))
  first, last = outer(start), outer(end)
  corner = (first[0] + last[0] - cx, first[1] + last[1] - cy)
  inner = [(cx + (radius - edge_width) * math.cos(math.radians(start + i * 90 / 16)),
            cy + (radius - edge_width) * math.sin(math.radians(start + i * 90 / 16))) for i in range(17)]
  points = [corner, first, *inner, last]
  return rl.ffi.new('struct Vector2[]', points), len(points)


# Eight fixed 20-point meshes (~1.3 KiB), allocated once; no per-frame buffers.
_BSD_CORNER_MESHES = {(x, y, width): _bsd_corner_mesh(x, y, start, width)
                      for x, y, start in ((72, 72, 180), (72, 408, 90),
                                          (1848, 72, 270), (1848, 408, 0))
                      for width in (24, 48)}


def vehicle_data_ready(snapshot):
  if snapshot is None:
    return False
  value = snapshot[1]
  return bool(value.get('alive', {}).get('carState') and value.get('valid', {}).get('carState')
              and value.get('events', {}).get('carState'))


def vehicle_motion_fresh(snapshot, now):
  if not vehicle_data_ready(snapshot):
    return False
  try:
    received, record = snapshot
    ages = (now - received, record['sent'] - record['received']['carState'])
    return (all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in ages)
            and all(0 <= age <= .3 for age in ages) and sum(ages) <= .3)
  except (KeyError, TypeError, ValueError, OverflowError):
    return False


def hud_radar_source_times(snapshot, now):
  """Lead chronology resets associations; only fresh raw track packets renew them."""
  received, record = snapshot
  sent = record.get('sent')
  if not finite_number(sent) or not 0 <= now - received <= .3:
    return ()
  mono, alive, valid, events = (record.get(name) for name in ('mono', 'alive', 'valid', 'events'))
  if not all(isinstance(table, dict) for table in (mono, alive, valid, events)):
    return ()
  times = []
  for service, ttl_ns in (('radarState', RADAR_AGE_NS), ('liveTracks', CUT_IN_AGE_NS)):
    stamp = mono.get(service)
    source_age_ns = sent * 1e9 - stamp if type(stamp) is int and 0 < stamp < 2**64 else -1
    live = alive.get(service) and valid.get(service) and events.get(service)
    remaining_ns = ttl_ns - (now - received) * 1e9
    times.append(stamp if live and 0 <= source_age_ns <= remaining_ns else None)
  return tuple(times)


def charging_parked(snapshot, now):
  if not vehicle_motion_fresh(snapshot, now):
    return None
  received, record = snapshot
  monotonic_times = record.get('mono')
  source_ns = monotonic_times.get('carState') if isinstance(monotonic_times, dict) else None
  if type(source_ns) is not int or not 0 < source_ns < 2**64:
    return None
  source_age = record['sent'] - source_ns / 1e9
  if not 0 <= source_age <= .3 or now - received + source_age > .3:
    return None
  battery = record.get('battery_hud')
  parked = battery.get('parked') if isinstance(battery, dict) else None
  return parked if type(parked) is bool else None


def temperature_label(health):
  value = health.get('temp_c')
  if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value) or not -20 <= value <= 150:
    return '--°C', UNKNOWN
  color = NORMAL if value <= 70 else TELEMETRY_ORANGE if value <= 80 else ERROR
  return f'{value:.1f}°C', color


def power_label(health):
  value = health.get('power_w')
  if (not isinstance(value, (int, float)) or isinstance(value, bool)
      or not math.isfinite(value) or not 0 <= value <= 200):
    return '-- W'
  return f'{value:.1f} W'


def health_banner(health, language):
  thermal = health.get('thermal_severity')
  if thermal in ('warning', 'error'):
    trip = health.get('thermal_trip') or {}
    temp, limit = trip.get('temp_c'), trip.get('limit_c')
    detail = ''
    if all(isinstance(v, (int, float)) and math.isfinite(v) for v in (temp, limit)):
      detail = f" · {temp:.1f}°C / {'기준' if language == 'ko' else 'limit'} {limit:.1f}°C"
    if language == 'ko':
      title = 'Jetson 과열' if thermal == 'error' else 'Jetson 온도 높음'
      message = f'{title}{detail} · 냉각 상태 확인'
    else:
      title = 'Jetson overheating' if thermal == 'error' else 'Jetson temperature high'
      message = f'{title}{detail} · Check cooling'
    return message, ERROR if thermal == 'error' else WARNING
  if health.get('severity', 'unknown') != 'ok':
    reason = health.get('reason') or ('온도·상태 정보 없음' if language == 'ko' else 'Temperature/health unavailable')
    return f'Jetson: {reason}', ERROR if health.get('severity') == 'error' else WARNING
  return '', NORMAL


class HealthRenderer(ClusterUiRenderer):
  deduplicate_radar_markers = True
  _pv5_carrot_status = 0
  # Renderer recreation for USB/FPS changes must not establish a new baseline.
  # A process restart (including a host reboot/runtime update) starts a session.
  _trip_soc = TripSocUsage()
  _trip_soc_history = TripSocHistory()
  _telemetry_font = None
  _pv5_hud_gear = None
  _yolo_view = None
  _track_label_path = (Path(os.environ.get('PV5_RADAR_LABEL_DIR', '/run/pv5-radar-labels')) / 'labels.json'
                       if os.environ.get('PV5_RADAR_LABELS') == '1' else None)

  def open(self, hidden=False):
    if self._window_open:
      return
    super().open(hidden=hidden)
    if self._track_label_path is not None:
      from cluster_renderer import CLUSTER_DIR
      from cluster_track_models import load_track_models
      self._track_texture, self._track_tiles = self._load_camera_track_atlas(CLUSTER_DIR / 'assets/images/track_classes.png')
      try:
        self._track_models = load_track_models(CLUSTER_DIR / 'assets/models/track_classes.json')
      except (OSError, ValueError, KeyError, RuntimeError, MemoryError) as exc:
        print(f'Track model load failed: {exc}')
    # Only this readout uses regular weight. Load its small glyph set once.
    chars = '0123456789.- WC°|'
    glyphs = rl.ffi.new('int[]', [ord(char) for char in chars])
    # pyray takes the address of CFFI arrays, so pass the int* API expects.
    font = rl.load_font_ex(str(OPENPILOT_FONT_DIR / 'Inter-Regular.ttf'), 52, rl.ffi.cast('int *', glyphs), len(chars))
    if font.texture.id > 0 and font.texture.id != rl.get_font_default().texture.id:
      self._telemetry_font = font
      rl.set_texture_filter(font.texture, rl.TextureFilter.TEXTURE_FILTER_BILINEAR)

  def usb_brightness_setting(self, state, setting):
    from hud_protocol import read_snapshot
    from hud_bsd import flashing_sides, lane_departure_critical_fresh, lane_departure_sides, warning_sides, WarningBrightness
    if not hasattr(self, '_bsd_brightness'):
      self._bsd_brightness = WarningBrightness()
    snapshot, now = read_snapshot(), time.monotonic()
    warnings = warning_sides(state, snapshot, now)
    signals = (getattr(state, 'left_signal', False), getattr(state, 'right_signal', False))
    brightness = self._bsd_brightness.update(setting, warnings, signals)
    urgent = getattr(getattr(state, 'alert', None), 'alert_type', '') == OEM_LDW_BSD_CRITICAL_ALERT
    if (urgent and lane_departure_critical_fresh(snapshot, now)) or any(lane_departure_sides(snapshot, now)):
      return 100
    if snapshot is None or any(flashing_sides(warnings, signals)):
      return brightness
    received, record = snapshot
    remaining_ns = record.get('parked_screen_off_ns')
    if (type(remaining_ns) is int and 0 <= (now - received) * 1e9 < remaining_ns <= PARKED_FRESH_NS
        and getattr(state, 'pv5_hud_gear', None) == 'P' and getattr(state, 'onroad', False)):
      alert = getattr(state, 'alert', None)
      if getattr(alert, 'status', None) == 2:
        return 100
      if not getattr(alert, 'size', 0):
        return None  # The USB resolver uses this for hardware backlight off.
    parked = record.get('parked_brightness')
    if isinstance(parked, list) and len(parked) == 2:
      percent, remaining = parked
      if (type(percent) is int and 1 <= percent <= 100 and type(remaining) in (int, float)
          and 0 <= now - received < remaining <= .25):
        return percent
    return brightness

  def _host_metrics(self):
    from hud_runtime_stats import RuntimeFooterSampler
    if not hasattr(self, '_runtime_footer'):
      self._runtime_footer = RuntimeFooterSampler(timing_enabled=True, compare_quality=PERF_DIAGNOSTICS)
    return self._runtime_footer.sample()

  def _draw_runtime_line(self, segments, right_x, y, max_width, size, key):
    # The four timing readouts share one row. Use the font's native advances
    # there so normal two-digit durations fit at 18px in both panel layouts.
    spacing = 0 if key == 'comma-infer' else 1
    if not hasattr(self, '_runtime_line_layouts'):
      self._runtime_line_layouts = {}
    cached = self._runtime_line_layouts.get(key)
    if cached is None or cached[0] != segments:
      widths = [self._measure_text(text, size, spacing)[0] for text, _ in segments]
      while sum(widths) > max_width and size > 12:
        size -= 1
        widths = [self._measure_text(text, size, spacing)[0] for text, _ in segments]
      self._runtime_line_layouts[key] = segments, size, widths
    _, size, widths = self._runtime_line_layouts[key]
    width = sum(widths)
    x = right_x - 4 - width
    # Stable contrast for white/amber/red values in both light and dark themes.
    rl.draw_rectangle(int(x - 4), int(y - size * .7), int(width + 8), int(size * 1.4 + 2), rl_color((0, 0, 0), 205))
    for (text, color), advance in zip(segments, widths, strict=True):
      rl.draw_text_ex(self._font_for_text(text), text, rl.Vector2(x, y - size * .5), size, spacing, rl_color(color))
      x += advance

  def _draw_status_footer(self, state, *, include_core_usage=True):
    # Keep device usage visible alongside the trip report as well.
    super()._draw_status_footer(state, include_core_usage=True)

  def _draw_cluster_core_usage(self, text, *, right_x=DESIGN_WIDTH):
    from hud_runtime_stats import footer_segments
    segments = footer_segments(self._system_stats.sample(), self._host_metrics(), self.language)
    self._draw_runtime_line(segments, right_x, 464, 760, 21, 'resources')

  def _draw_battery_panel(self, state):
    super()._draw_battery_panel(state)
    used = getattr(self, '_trip_soc_used', None)
    right = self._information_panel_x(NAVI_LIVE_PANEL_X) + NAVI_LIVE_PANEL_W * .30
    self._draw_text(self._ellipsize_text(trip_soc_label(used, self.language), 28,
                                      NAVI_LIVE_PANEL_W * .30 - 48), right, 169, 28,
                    NORMAL if used is not None and used < 0 else self._current_theme().muted,
                    anchor='right')

  def _draw_charging_detail(self, state):
    super()._draw_charging_detail(state)
    if getattr(self, '_pv5_hud_gear', None) != 'P':
      return
    # The module grid ends at 177 and the cell voltage chart starts below this row.
    x = self._driving_panel_offset_design_x() + 24
    ko = self.language == 'ko'
    data = state.tpms
    theme = self._current_theme()
    if getattr(state, 'is_real_pv5', False):
      prefix = 'P   타이어 좌/우    앞 ' if ko else 'P   TPMS    Front L/R '
      rear = '    뒤 ' if ko else '    Rear L/R '
      cursor = x
      pieces = ((prefix, None), ('', data.fl), (' / ', None), ('', data.fr), (rear, None),
                ('', data.rl), (' / ', None), ('', data.rr), (' psi', None))
      for label, value in pieces:
        text, ink = (label, theme.text) if label else pv5_tire_reading(value, theme.muted)
        if not label and text != '--' and not theme.is_dark:
          self._draw_text_with_stroke(text, cursor, 188, 17, ink, (0, 0, 0), 1)
        else:
          self._draw_text(text, cursor, 188, 17, ink)
        cursor += self._measure_text(text, 17)[0]
    else:
      def pressure(value):
        return '--' if value is None else f'{value:.0f}'
      tires = (f"{'앞' if ko else 'Front L/R'} {pressure(data.fl)} / {pressure(data.fr)}"
               f"    {'뒤' if ko else 'Rear L/R'} {pressure(data.rl)} / {pressure(data.rr)} psi")
      self._draw_text(('P   타이어 좌/우    ' if ko else 'P   TPMS    ') + tires,
                      x, 188, 17, theme.text)
    report = state.trip_report
    if report is not None and math.isfinite(report.distance_m) and report.distance_m >= 0:
      trip = ('주행거리  ' if ko else 'Trip  ') + format_trip_distance(report.distance_m, self.is_metric)
      self._draw_text(trip, x + 640, 188, 17, self._current_theme().text)

  def _draw_hud_lane_navigation(self, state):
    self._battery_driving_layout = True
    if getattr(self, '_vehicle_data_current', False):
      super()._draw_hud_lane_navigation(state)
    self._draw_host_telemetry(NAVI_LIVE_PANEL_X - 112, 86)

  def _draw_steering_output_block(self, state):
    x = SIDE_GAUGE_LEFT_CENTER_X + (SIDE_GAUGE_COLUMN_GAP - 4) / 2
    self._draw_host_telemetry(x, 28)
    super()._draw_steering_output_block(state)
    status = state.pv5_lane_center_status
    fraction = state.pv5_lane_center_fraction if status == 'correcting' else 0.0
    active = status == 'correcting' and math.isfinite(fraction) and 0 < abs(fraction) <= 1.0
    ko = self.language == 'ko'
    if active:
      label = ('차선 보정 ' if ko else 'Edge ') + ('‹' if fraction < 0 else '›')
    elif status in LANE_CENTER_STATUS:
      label = LANE_CENTER_STATUS[status][0 if ko else 1]
    else:
      return
    y = SIDE_GAUGE_BOTTOM + 43
    color = (100, 200, 255) if active else UNKNOWN
    half_bar = 82
    rl.draw_rectangle(int(x - 101), int(y - 12), 202, 44, rl_color((5, 9, 12), 225))
    self._draw_text(self._ellipsize_text(label, 22, 190), x, y, 22, color, anchor='center')
    rl.draw_rectangle(int(x - half_bar), int(y + 17), half_bar * 2, 7, rl_color((52, 62, 74)))
    if active:
      width = max(1, round(half_bar * abs(fraction)))
      rl.draw_rectangle(int(x - width if fraction < 0 else x), int(y + 17), width, 7, rl_color(color))

  def _close_ar(self):
    view = getattr(self, '_ar_panel', None)
    if view is not None:
      self._ar_panel = None
      view.close()

  def close(self):
    self._close_ar()
    self._close_yolo_view()
    if self._track_models:
      from cluster_track_models import unload_track_models
      unload_track_models(self._track_models)
      self._track_models = None
    if self._track_texture is not None:
      rl.unload_texture(self._track_texture)
      self._track_texture = self._track_tiles = None
    footer = getattr(self, '_runtime_footer', None)
    if footer is not None:
      footer.close()
      del self._runtime_footer
    if self._telemetry_font is not None:
      rl.unload_font(self._telemetry_font)
      self._telemetry_font = None
    super().close()

  def _close_yolo_view(self):
    if self._yolo_view is not None:
      self._yolo_view.close()
      self._yolo_view = None

  def set_screen_mode(self, screen_mode):
    super().set_screen_mode(screen_mode)
    if self.screen_mode != CLUSTER_SCREEN_MODE_PV5_AR:
      self._close_ar()
      self._ar_retry_after = 0.
    if self.screen_mode != CLUSTER_SCREEN_MODE_YOLO:
      self._close_yolo_view()

  def _draw_yolo_panel(self, state):
    if getattr(getattr(state, 'alert', None), 'status', None) == 2:
      return  # The critical alert is drawn last across the full panel.
    if self._yolo_view is None:
      from hud_yolo_view import YoloView
      self._yolo_view = YoloView()
    self._yolo_view.draw(self, self._information_panel_x(NAVI_LIVE_PANEL_X), NAVI_LIVE_PANEL_W,
                         self._yolo_enabled, state.onroad)

  def _can_readouts(self, state, battery, snapshot, now, current):
    self._held_speed_kph = None
    self._speed_ready = self._vehicle_data_current
    self._held_cells = self._held_temps = None
    parked = self._offroad_park_display
    if snapshot is None or not (parked or getattr(state, 'is_real_pv5', False) and getattr(state, 'onroad', False)):
      self._can_session = None
      return battery
    received, record = snapshot
    sent = record.get('sent')
    if not finite_number(sent) or not finite_number(received) or not 0 <= now - received < .5:
      self._can_session = None
      return battery
    session = (self.screen_mode, parked, getattr(state, 'trip_start_ns', None))
    if (getattr(self, '_can_session', None) != session or not 0 <= received - self._can_received < .5
        or sent < self._can_sent or now < self._can_now):
      self._can_session = session
      self._can_battery = CanBatteryDisplayHold()
      self._can_speed = CanSpeedDisplayHold()
    self._can_received, self._can_sent, self._can_now = received, sent, now
    if not parked and self._pv5_hud_gear == 'R':
      self._can_speed.speed = None
    elif not parked:
      self._speed_ready = current
      self._held_speed_kph = self._can_speed.update(state, snapshot, now, current)
    shown = self._can_battery.update(battery, snapshot, now)
    if shown is not battery:
      # Keep the charge overview separate from ChargeHistory and its energy integral.
      if battery.value('cell_voltages_v') is None:
        self._held_cells = shown.value('cell_voltages_v')
      if battery.value('module_temps_c') is None:
        self._held_temps = shown.value('module_temps_c')
    return shown

  def _draw_driving_mode_indicator(self, state, *, center_x=None, center_y=None):
    status = self._pv5_carrot_status
    if not (status and state.onroad and state.is_real_pv5):
      if center_x is None and center_y is None:
        return super()._draw_driving_mode_indicator(state)
      return super()._draw_driving_mode_indicator(state, center_x=center_x, center_y=center_y)
    from cluster_renderer import SPEED_DRIVING_MODE_CENTER_X, SPEED_DRIVING_MODE_CENTER_Y
    self._draw_text_with_stroke(
      'Carrot+' if status == 3 else 'Carrot',
      SPEED_DRIVING_MODE_CENTER_X if center_x is None else center_x,
      SPEED_DRIVING_MODE_CENTER_Y if center_y is None else center_y,
      22.0, (180, 180, 180, 230) if status == 1 else (0, 255, 0, 230),
      (5, 9, 12), 2, anchor="center", cache=True,
    )

  def render(self, state, signal_lights=None):
    from hud_protocol import read_snapshot
    from hud_bsd import lane_departure_critical_fresh, lane_departure_sides, side_object_mask, warning_sides, WarningPulse
    snapshot = read_snapshot()
    now = time.monotonic()
    self._offroad_park_display = offroad_park_display(snapshot, now)
    if snapshot and 'pv5_park_offroad_ns' in snapshot[1] and not self._offroad_park_display:
      snapshot = None
    self._vehicle_data_current = vehicle_data_ready(snapshot)
    self._hud_packet_present = snapshot is not None
    from hud_protocol import carrot_display_status
    self._pv5_carrot_status = carrot_display_status(snapshot, now) if self._vehicle_data_current and not self._offroad_park_display else 0
    if (getattr(getattr(state, 'alert', None), 'alert_type', '') == OEM_LDW_BSD_CRITICAL_ALERT
        and not lane_departure_critical_fresh(snapshot, now)):
      state = replace(state, alert=None)
    # Saved flags in a fresh HUD packet. Older senders had the detector always on.
    self._yolo_enabled = (snapshot[1].get('params', {}).get('JetsonYoloEnabled', 'MQ==') == 'MQ=='
                          if snapshot is not None else None)
    if self._track_label_path is not None:
      self._label_snapshot = snapshot if self._vehicle_data_current and self._yolo_enabled else None
      self.hud_track_classes = None
      self.hud_labeled_radar_points = ()
    if not self._vehicle_data_current:
      self._model_call = None
      self._model_drops = None
      self._next_model_call = 0.
    elif now >= getattr(self, '_next_model_call', 0.):
      from hud_runtime_stats import model_diagnostics_sample
      self._model_call, self._model_drops = model_diagnostics_sample(snapshot, now)
      self._next_model_call = now + 1.
    self._bsd_warning = warning_sides(state, snapshot, now, include_early=True)
    if not hasattr(self, '_bsd_pulse'):
      self._bsd_pulse = WarningPulse()
    self._bsd_alpha = self._bsd_pulse.update(self._bsd_warning,
                                            (getattr(state, 'left_signal', False),
                                             getattr(state, 'right_signal', False)), now=now)
    if not hasattr(self, '_lane_departure_pulse'):
      self._lane_departure_pulse = WarningPulse()
    lane_departure = lane_departure_sides(snapshot, now)
    self._side_object_mask = 0
    self._lane_departure_alpha = self._lane_departure_pulse.update(lane_departure, lane_departure, now=now)
    self.host_health = _fresh(STATUS, time.monotonic())
    self.host_telemetry_drawn = False
    self._battery_driving_layout = False
    battery = remote_panel(snapshot, now)
    vehicle_current = self._vehicle_data_current and vehicle_motion_fresh(snapshot, now)
    self._hud_radar_source_times = (hud_radar_source_times(snapshot, now)
                                    if vehicle_current and getattr(state, 'is_real_pv5', False) else ())
    self._nav_drive_vehicle_ready = vehicle_current
    if (vehicle_current and getattr(state, 'is_real_pv5', False) and getattr(state, 'onroad', False)
        and not any(lane_departure) and not any(self._bsd_warning)):
      self._side_object_mask = side_object_mask(snapshot, now)
    if getattr(self, 'screen_mode', None) in (CLUSTER_SCREEN_MODE_NAV_DRIVE, CLUSTER_SCREEN_MODE_PV5_AR):
      from cluster_nav_traffic import traffic_for_hud
      state = replace(state, nav_drive_traffic=traffic_for_hud(snapshot, state.navi_live, now) if vehicle_current else None)
    self._pv5_hud_gear = getattr(state, 'pv5_hud_gear', None) if vehicle_current else None
    if (hasattr(self, '_label_reader') and
        (not self._label_snapshot or not state.onroad or self._pv5_hud_gear == 'R'
         or getattr(getattr(state, 'alert', None), 'status', None) == 2)):
      self._label_reader.reset(time.monotonic_ns())
    self._trip_soc_used = self._trip_soc.update(battery, vehicle_current)
    requested_ar = getattr(self, 'screen_mode', None) == CLUSTER_SCREEN_MODE_PV5_AR
    self._ar_frame = None
    if (requested_ar and now >= getattr(self, '_ar_retry_after', 0.) and vehicle_current
        and not self._offroad_park_display and state.onroad
        and getattr(state, 'is_real_pv5', False) and getattr(state, 'gear_text', None) == 'D'
        and self._pv5_hud_gear not in ('P', 'R') and getattr(getattr(state, 'alert', None), 'status', None) != 2):
      self._ar_frame = (battery, snapshot, now)
    elif requested_ar:
      self._close_ar()
    battery_screen = (self._offroad_park_display or getattr(self, 'screen_mode', None) == CLUSTER_SCREEN_MODE_BATTERY
                      or (requested_ar and self._ar_frame is None))
    trip_start_ns = getattr(state, 'trip_start_ns', None)
    if (battery_screen or requested_ar) and type(trip_start_ns) is int and 0 < trip_start_ns < 2**64 and snapshot is not None:
      received, record = snapshot
      sent = record.get('sent')
      if finite_number(received) and 0 <= now - received < 0.5 and finite_number(sent):
        elapsed = sent - trip_start_ns / 1e9 + (now - received)
        driving = vehicle_current and getattr(state, 'trip_driving', False)
        trip = self._trip_soc_history
        trip.update(trip_start_ns, elapsed, driving, battery)
        if trip.snapshot:
          report = getattr(state, 'trip_report', None) or TripReportState()
          state = replace(state, trip_report=replace(report, soc_history=trip.snapshot, soc_elapsed_s=trip.elapsed_s))
    if not hasattr(self, '_charge_session'):
      self._charge_session = ChargeSession()
    parked = charging_parked(snapshot, now) if battery_screen else False
    history = self._charge_session.update(battery, self._offroad_park_display or parked, now)
    if (battery_screen or battery.value('can_pack_power_kw') is not None or battery.value('pack_power_kw') is not None
        or battery.value(PV5_CAN_REGEN_LIMIT_FIELD) is not None):
      state = replace(state, battery=battery, charging_history=history)
    if not hasattr(self, '_battery_view'):
      self._battery_view = StationaryBatteryView()
    stationary_detail = self._battery_view.update(
      getattr(state, 'battery', None), getattr(state, 'gear_text', ''), getattr(state, 'speed_kph', None),
      battery_screen and vehicle_current, now)
    self._charging_dashboard_active = self._offroad_park_display or history is not None or stationary_detail
    self._ar_summary = None
    if requested_ar and self._pv5_hud_gear == 'P':
      from hud_ar_trip import eligible
      if eligible(state, vehicle_current, self._offroad_park_display, history):
        self._ar_summary = battery
    # Never feed held readings back to trip accounting, motion checks or charging history.
    shown = self._can_readouts(state, battery, snapshot, now, vehicle_current)
    if shown is not battery:
      state = replace(state, battery=shown)
      if (vehicle_current and self._trip_soc_used is None and self._trip_soc.initial is not None
          and shown.value(PV5_CAN_SOC_FIELD) is not None):
        self._trip_soc_used = round(self._trip_soc.initial - shown.value(PV5_CAN_SOC_FIELD), 1)
    if requested_ar and self._ar_frame is None:
      # Park, reverse, invalid identity, critical alerts and stale data keep the
      # existing battery-mode fallback, without changing the saved selection.
      self.screen_mode = CLUSTER_SCREEN_MODE_BATTERY
      try:
        super().render(state, signal_lights)
      finally:
        self._ar_summary = None
        self.screen_mode = CLUSTER_SCREEN_MODE_PV5_AR
    else:
      try:
        super().render(state, signal_lights)
      finally:
        self._ar_frame = None

  def _render_world(self, state, signal_lights=None):
    if (getattr(self, '_ar_frame', None) or getattr(self, '_ar_summary', None) is not None
        or getattr(self, '_offroad_park_display', False) or self._pv5_hud_gear == 'R'):
      self._clear_world()
    else:
      if ((self._track_tiles or self._track_models) and getattr(self, '_label_snapshot', None)
          and state.onroad
          and getattr(getattr(state, 'alert', None), 'status', None) != 2):
        if not hasattr(self, '_label_reader'):
          from hud_track_classes import TrackClassReader
          self._label_reader = TrackClassReader(self._track_label_path)
        reader = self._label_reader
        hud = self._label_snapshot[1]
        if reader.radar_rows.present(hud):
          names = reader.read(self._label_snapshot, time.monotonic_ns())
          points = reader.radar_rows.for_display(hud, names, state.speed_kph)
          self.hud_labeled_radar_points = points
          if points:
            self.hud_track_classes = reader.radar_rows.display_names
        elif (not hud.get('valid', {}).get('liveTracks') or not hud.get('alive', {}).get('liveTracks')
              or not hud.get('events', {}).get('liveTracks') or reader.radar_rows.event is None
              or reader.radar_rows.event.logMonoTime == hud.get('mono', {}).get('liveTracks')):
          reader.reset(time.monotonic_ns())
        # If the subscriber is one generation behind, wait for its decoded
        # event. The reader checks elapsed source and host time on catch-up.
      super()._render_world(state, signal_lights)

  def _draw_hud(self, state, signal_lights=None):
    if MAP_KEY in self._navi_media_textures and not self._navi_map_frame_present(state.navi_dashboard):
      self._unload_navi_media_texture(self._navi_media_textures.pop(MAP_KEY))
    summary = getattr(self, '_ar_summary', None)
    if summary is not None:
      rl.rl_push_matrix()
      try:
        from hud_ar_trip import draw_summary
        rl.rl_scalef(self.width / DESIGN_WIDTH, self.height / DESIGN_HEIGHT, 1.)
        draw_summary(self, state, summary)
        lights = signal_lights if signal_lights is not None else self._turn_signal_lights(state)
        for side, active in zip(('left', 'right'), lights):
          self._draw_turn_signal(side, active, show_inactive=False)
        self._draw_driving_popup(state, CLUSTER_SCREEN_MODE_FULLSCREEN_3D)
        return
      except Exception:
        # Preserve the normal Park view and final alert layer on a renderer fault.
        self._ar_summary = None
      finally:
        rl.rl_pop_matrix()
    frame = getattr(self, '_ar_frame', None)
    if frame is not None:
      battery, snapshot, now = frame
      try:
        from hud_ar import ArPanel
        if getattr(self, '_ar_panel', None) is None:
          self._close_live_road_camera()
          self._ar_panel = ArPanel()
        source = getattr(self, 'ar_source', None)
        lights = signal_lights if signal_lights is not None else self._turn_signal_lights(state)
        inset = 26 if health_banner(self.host_health, self.language)[0] else 0
        rl.rl_push_matrix()
        try:
          rl.rl_scalef(self.width / DESIGN_WIDTH, self.height / DESIGN_HEIGHT, 1.)
          self._ar_panel.draw(self, state, lights, battery, snapshot, source() if source else None, now, inset)
        finally:
          rl.rl_pop_matrix()
      except Exception as exc:
        # A missing optional module, failed mesh or malformed scene must not
        # bypass the normal alert overlay or trigger a retry on every frame.
        import logging
        logging.getLogger(__name__).warning('PV5 AR unavailable (%s)', type(exc).__name__)
        self._ar_retry_after = now + 5.
        self._ar_frame = None
        self._close_ar()
        rl.rl_draw_render_batch_active()
        self._clear_world()
        self.screen_mode = CLUSTER_SCREEN_MODE_BATTERY
        try:
          super()._draw_hud(state, signal_lights)
        finally:
          self.screen_mode = CLUSTER_SCREEN_MODE_PV5_AR
      return
    if self._pv5_hud_gear != 'R':
      return super()._draw_hud(state, signal_lights)
    theme = self._current_theme()
    ko = self.language == 'ko'
    rl.rl_push_matrix()
    rl.rl_scalef(self.width / DESIGN_WIDTH, self.height / DESIGN_HEIGHT, 1.)
    try:
      # The available video is forward-facing. The R page has no camera,
      # projected path, obstacle distances, or steering-derived geometry.
      self._draw_text('R', 620, 250, 175, theme.text, anchor='center')
      rl.draw_rectangle(818, 158, 3, 182, rl_color(theme.faint))
      self._draw_text('후진' if ko else 'Reverse', 885, 225, 62, theme.text)
      self._draw_text('차량 후방 카메라와 주변을 확인하세요' if ko else 'Check the vehicle’s rear camera and surroundings',
                      885, 300, 29, theme.muted)
      left, right = signal_lights if signal_lights is not None else self._turn_signal_lights(state)
      self._draw_turn_signal('left', left, show_inactive=False)
      self._draw_turn_signal('right', right, show_inactive=False)
      self._draw_driving_popup(state, CLUSTER_SCREEN_MODE_FULLSCREEN_3D)
      self._draw_status_footer(state)
    finally:
      rl.rl_pop_matrix()

  def _nav_drive_vehicle_current(self, state):
    return state.onroad and getattr(self, '_nav_drive_vehicle_ready', False)

  def _draw_speed_block(self, state, *, tpms_offset_x=0.):
    if getattr(self, '_speed_ready', getattr(self, '_vehicle_data_current', False)):
      return super()._draw_speed_block(state, tpms_offset_x=tpms_offset_x)
    # During a gap draw only the speed digits; never reuse gear, engagement or steering.
    held = getattr(self, '_held_speed_kph', None)
    text = str(round(display_speed(held, self.is_metric))) if held is not None else None
    battery = getattr(state, 'battery', None)
    if (getattr(state, 'is_real_pv5', False) and battery is not None
        and (battery.value('can_pack_power_kw') is not None or battery.value(PV5_CAN_REGEN_LIMIT_FIELD) is not None)):
      # The normal power row shares the TPMS transform, but must not replay tire data.
      shifted = abs(tpms_offset_x) > .001
      if shifted:
        rl.rl_push_matrix()
        rl.rl_translatef(tpms_offset_x, 0., 0.)
      try:
        self._draw_power_readout(state)
      finally:
        if shifted:
          rl.rl_pop_matrix()
    if getattr(self, 'screen_mode', None) == CLUSTER_SCREEN_MODE_BATTERY:
      if text is not None:
        state = replace(state, gear_text='', cruise_kph=None, steering_output_normalized=None)
      return self._draw_battery_speed(state, text)
    self._draw_speed_panel_bg()
    size = SPEED_VALUE_FONT_SIZE * .86 if text and len(text) > 2 else SPEED_VALUE_FONT_SIZE
    self._draw_text_with_stroke(text or '--', SPEED_VALUE_CENTER_X, SPEED_VALUE_CENTER_Y,
                                size, WHITE if text else UNKNOWN, (0, 0, 0), 3, anchor='center')

  def _draw_tpms_status(self, state):
    super()._draw_tpms_status(state)
    self._draw_power_readout(state)

  def _draw_power_readout(self, state):
    if self.screen_mode == CLUSTER_SCREEN_MODE_DEBUG_GRAPH:
      return
    battery = state.battery
    power = battery.value('can_pack_power_kw') if battery is not None else None
    unit = 'kW'
    if power is None and battery is not None:
      power = battery.value('pack_power_kw')
      unit = 'OBD kW'
    is_pv5 = getattr(state, 'is_real_pv5', False)
    if power is None and not is_pv5:
      return

    # Share the TPMS transform so the reading follows the edge of either driving panel.
    right = self._power_readout_right(state)
    if self.screen_mode == CLUSTER_SCREEN_MODE_BATTERY:
      center_y = DESIGN_HEIGHT - 56
    else:
      center_y = TPMS_STATUS_CAR_CENTER_Y - TPMS_STATUS_ICON_H / 2 - 8 - SPEED_VALUE_FONT_SIZE / 2
    number_size = SPEED_VALUE_FONT_SIZE
    if power is not None:
      unit_size = 24
      unit_width = self._measure_text(unit, unit_size)[0] + 9
      number = format_pack_power_kw(power)
      width = self._measure_text(number, SPEED_VALUE_FONT_SIZE)[0]
      number_size *= min(1., (258 - unit_width) / max(width, 1.))
    if is_pv5:
      limit = battery.value(PV5_CAN_REGEN_LIMIT_FIELD) if battery is not None else None
      limit_y = center_y - number_size / 2 - 21
      self._draw_text_with_stroke(self._regen_limit_text(limit), right, limit_y, 22,
                                  WHITE if limit is not None else UNKNOWN, (0, 0, 0), 2, anchor='right')
    if power is None:
      return

    color = (80, 235, 140) if number.startswith('-') else WHITE
    self._draw_text_with_stroke(number, right - unit_width, center_y, number_size,
                                color, (0, 0, 0), 3, anchor='right')
    self._draw_text_with_stroke(unit, right, center_y + (number_size - unit_size) * .27,
                                unit_size, color, (0, 0, 0), 2, anchor='right')

  def _draw_host_telemetry(self, x, y):
    temperature, temperature_color = temperature_label(self.host_health)
    power = power_label(self.host_health)
    power_color = UNKNOWN
    if power != '-- W':
      watts = self.host_health['power_w']
      power_color = NORMAL if watts <= 20 else TELEMETRY_ORANGE if watts < 30 else ERROR
    parts = ((power, power_color), (' | ', (245, 245, 245)), (temperature, temperature_color))
    font = self._telemetry_font if self._telemetry_font is not None else rl.get_font_default()
    measures = [self._measure_text(text, 26, 1, font) for text, _ in parts]
    size = 26 * min(1.0, 194 / max(1.0, sum(width for width, _ in measures)))
    if size < 26:
      measures = [self._measure_text(text, size, 1, font) for text, _ in parts]
    left = x - sum(width for width, _ in measures) * 0.5
    for (text, color), (width, height) in zip(parts, measures, strict=True):
      rl.draw_text_ex(font, text, rl.Vector2(left, y - height * 0.5), size, 1, rl_color(color))
      left += width
    self.host_telemetry_drawn = True

  def _draw_egpu_status(self, state):
    # Jetson telemetry is drawn with the side gauges.
    pass

  def _draw_inference_timing(self):
    from hud_runtime_stats import inference_segments
    right = DESIGN_WIDTH - (208 if self._panel_swap_active() else 24)
    if getattr(self, '_battery_driving_layout', False):
      right = self._information_panel_x(NAVI_LIVE_PANEL_X) + NAVI_LIVE_PANEL_W - 16
    host = self._host_metrics()
    if getattr(self, 'screen_mode', None) == CLUSTER_SCREEN_MODE_BATTERY:
      self._draw_runtime_line(inference_segments(host, include_best=False), right, 28, 520, 18, 'infer')
      return
    now = time.monotonic()
    call = getattr(self, '_model_call', None)
    drops = getattr(self, '_model_drops', None)
    segments = inference_segments(host, comma_ms=call[0] if call and now < call[1] else None,
                                  comma_drops=drops[0] if drops and now < drops[1] else None, include_comma=True)
    divider = next(i for i, (text, _) in enumerate(segments) if text == ' | ')
    self._draw_runtime_line(segments[:divider], right, 28, 520, 18, 'infer')
    self._draw_runtime_line(segments[divider+1:], right, 51, 520, 18, 'comma-infer')

  def _draw_alert_overlay(self, alert):
    left, right = getattr(self, '_bsd_warning', (False, False))
    lane_departure_alpha = getattr(self, '_lane_departure_alpha', (0, 0))
    if getattr(alert, 'status', None) == 2:
      lane_departure_alpha = (0, 0)
    if left or right or any(lane_departure_alpha):
      # Finish the existing HUD batch before the gradient's native quad changes
      # drawing state; otherwise preceding panel text can be clipped. No GPU wait.
      rl.rl_draw_render_batch_active()
    rl.rl_push_matrix()
    rl.rl_scalef(self.width / DESIGN_WIDTH, self.height / DESIGN_HEIGHT, 1.)
    try:
      # Fixed geometry reuses the current frame; no new detector, CAN poll or
      # process. Existing vehicle alerts are still drawn last over this cue.
      from hud_bsd import GRADIENT_ALPHA
      alphas = getattr(self, '_bsd_alpha', (255, 255))
      # Physical screen sides stay left/right even when the panels are swapped.
      for side, bsd in enumerate((left, right)):
        alpha = alphas[side] if bsd else lane_departure_alpha[side]
        if (getattr(self, '_side_object_mask', 0) & (1 << side) and not getattr(alert, 'size', 0)
            and not getattr(alert, 'status', 0) and not bsd and not alpha):
          x = 0 if side == 0 else int(DESIGN_WIDTH) - 82
          ink = (106, 231, 245)
          rl.draw_rectangle(x, 218, 82, 44, rl_color((6, 30, 45), 230))
          rl.draw_rectangle(x if side == 0 else x + 77, 218, 5, 44, rl_color(ink, 255))
          self._draw_text('옆 물체' if self.language == 'ko' else 'SIDE', x + 41, 240, 19, ink, anchor='center')
        if bsd or alpha:
          # One constant, translucent native quad per side. No image buffers,
          # shader, thread or timer. The center third remains untinted.
          # A same-side turn pulses the red bracket. Lane departure pulses its
          # whole amber cue, while a red BSD has precedence even in its off phase.
          rgb = BSD_RED if bsd else LANE_DEPARTURE_AMBER
          shade, clear = rl_color(rgb, GRADIENT_ALPHA), rl_color(rgb, 0)
          width = int(DESIGN_WIDTH / 3)
          rl.draw_rectangle_gradient_h(0 if side == 0 else int(DESIGN_WIDTH) - width,
                                       0, width, int(DESIGN_HEIGHT),
                                       shade if side == 0 else clear, clear if side == 0 else shade)
          if not alpha:
            continue
          # Three-sided brackets surround only the physical outer third.
          # Filled square outer corners keep the rounded inner wall/rail join.
          radius = 72
          corner_x = radius if side == 0 else int(DESIGN_WIDTH) - radius
          for edge_width, opacity in ((48, int(alpha * .3)), (24, alpha)):
            x = 0 if side == 0 else int(DESIGN_WIDTH) - edge_width
            color = rl_color(rgb, opacity)
            rl.draw_rectangle(x, radius, edge_width, int(DESIGN_HEIGHT) - 2 * radius, color)
            for corner_y in (radius, int(DESIGN_HEIGHT) - radius):
              points, count = _BSD_CORNER_MESHES[corner_x, corner_y, edge_width]
              rl.draw_triangle_fan(rl.ffi.addressof(points, 0), count, color)
            horizontal_x = radius if side == 0 else int(DESIGN_WIDTH) - width
            for y in (0, int(DESIGN_HEIGHT) - edge_width):
              # Fade both rails to transparent at the inner third boundary,
              # keeping the side wall bright without a hard-cut inner end.
              rl.draw_rectangle_gradient_h(horizontal_x, y, width - radius, edge_width,
                                           color if side == 0 else clear,
                                           clear if side == 0 else color)
      nav_drive = (getattr(self, 'screen_mode', None) == CLUSTER_SCREEN_MODE_NAV_DRIVE
                   and self._pv5_hud_gear != 'R' and not getattr(self, '_charging_dashboard_active', False))
      drawing_ar = getattr(self, '_ar_frame', None) is not None or getattr(self, '_ar_summary', None) is not None
      if not self.host_telemetry_drawn and not drawing_ar:
        # Keep the navigation lane row and the large clock free of host telemetry.
        if nav_drive:
          self._draw_host_telemetry(1505, 428)
        else:
          self._draw_host_telemetry(DESIGN_WIDTH - 100, TOP_STATUS_CENTER_Y)
      message, color = health_banner(self.host_health, self.language)
      if (not getattr(self, '_vehicle_data_current', True) and not getattr(self, '_offroad_park_display', False)
          and getattr(self, '_held_speed_kph', None) is None):
        if getattr(self, '_hud_packet_present', False):
          waiting = '콤마 데이터 수신 중 · CAN 데이터 대기' if self.language == 'ko' else 'Receiving HUD data · Waiting for CAN data'
        else:
          waiting = '젯링크 연결 대기 · 차량 정보 없음' if self.language == 'ko' else 'Waiting for Jetlink · Vehicle data unavailable'
        message = waiting + (' · ' + message if message else '')
        if color != ERROR:
          color = WARNING
      vehicle_alert = alert is not None and alert.size > 0 and (alert.text1 or alert.text2)
      if (not message and not vehicle_alert and not nav_drive and not drawing_ar and not getattr(self, '_charge_summary_drawn', False)
          and not getattr(self, '_offroad_park_display', False)):
        self._draw_inference_timing()
      if message and not vehicle_alert:
        rl.draw_rectangle(0, 0, int(DESIGN_WIDTH), 32, rl_color((0, 0, 0), 220))
        self._draw_text(self._ellipsize_text(message, 22, DESIGN_WIDTH - 40),
                        DESIGN_WIDTH / 2, 16, 22, color, anchor='center')
    finally:
      rl.rl_pop_matrix()
    # Vehicle alerts remain last and take precedence over the health strip.
    super()._draw_alert_overlay(alert)
