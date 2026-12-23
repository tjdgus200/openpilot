"""Bounded, local qlog summaries for Park View. No raw events leave this module."""

from collections import defaultdict
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
import math
import os
import re
import stat
import time

_ROUTE_SEGMENT = re.compile(r"([0-9a-f]{8}--[0-9a-f]{10})--(0|[1-9][0-9]{0,7})")
_MAX_TRIPS = 8
_MAX_POINTS = 250
_MAX_ENTRIES = 8192
_MAX_SEGMENTS = 48
_MAX_COMPRESSED_FILE = 4 * 1024 * 1024
_MAX_RAW_FILE = 8 * 1024 * 1024
_MAX_COMPRESSED_TOTAL = 32 * 1024 * 1024
_MAX_RAW_TOTAL = 96 * 1024 * 1024
_DEADLINE_S = 4
_NS = 1_000_000_000


class _IncompleteLog(Exception):
  pass


@dataclass
class _Budget:
  deadline: float = field(default_factory=lambda: time.monotonic() + _DEADLINE_S)
  segments: int = _MAX_SEGMENTS
  compressed: int = _MAX_COMPRESSED_TOTAL
  raw: int = _MAX_RAW_TOTAL

  def available(self):
    return self.segments > 0 and self.compressed > 0 and self.raw > 0 and time.monotonic() < self.deadline


@dataclass
class _Segment:
  wall_ms: int = 0
  start: int = 0
  stop: int = 0
  end_of_route: bool = False
  speeds: list = field(default_factory=list)
  alerts: list = field(default_factory=list)
  errors: int = 0
  fixes: dict = field(default_factory=lambda: defaultdict(list))


def _locked(folder):
  # Also reject a broken symlink at the logger lock pathname.
  return os.path.lexists(folder / "rlog.lock")


def _find_routes(root, deadline):
  routes = defaultdict(list)
  partial = False
  with os.scandir(root) as entries:
    for index, entry in enumerate(entries):
      if index == _MAX_ENTRIES or time.monotonic() >= deadline:
        partial = True
        break
      match = _ROUTE_SEGMENT.fullmatch(entry.name)
      if match and entry.is_dir(follow_symlinks=False):
        name, number = match.groups()
        try:
          modified = entry.stat(follow_symlinks=False).st_mtime_ns
        except FileNotFoundError:  # loggerd retention may remove a route
          partial = True
          continue
        routes[name].append((int(number), modified, Path(entry.path)))
  # logger_get_identifier starts each route with an eight-digit hex RouteCount.
  # Retention or uploads can change the mtime of an older segment directory.
  def latest(item):
    name, parts = item
    return int(name[:8], 16), max(part[1] for part in parts)

  return sorted(routes.items(), key=latest, reverse=True), partial


def _coordinates(fix):
  lat, lon = fix.latitude, fix.longitude
  if not fix.hasFix or not -90 <= lat <= 90 or not -180 <= lon <= 180 or (lat == 0 and lon == 0):
    return None
  if not 0 < fix.horizontalAccuracy <= 100:
    return None
  return [round(lat, 6), round(lon, 6)]


def _decode(raw, schema, number, deadline):
  segment = _Segment()
  expected_start = "startOfRoute" if number == 0 else "startOfSegment"
  end_seen = False
  for index, event in enumerate(schema.read_multiple_bytes(raw)):
    if index % 128 == 0 and time.monotonic() >= deadline:
      raise _IncompleteLog
    if end_seen:  # the end sentinel is the final Event written by loggerd
      raise _IncompleteLog
    kind = event.which()
    mono = event.logMonoTime
    if kind == "sentinel":
      sentinel = str(event.sentinel.type)
      if sentinel == expected_start and not segment.start:
        segment.start = mono
      elif sentinel in ("endOfSegment", "endOfRoute") and segment.start and mono >= segment.start:
        segment.stop = mono
        segment.end_of_route = sentinel == "endOfRoute"
        end_seen = True
      else:
        raise _IncompleteLog
    elif kind == "initData":
      segment.wall_ms = event.initData.wallTimeNanos // 1_000_000
    elif segment.start:
      if kind == "carState":
        speed = event.carState.vEgo if event.valid else math.nan
        segment.speeds.append((mono, speed))
      elif kind == "errorLogMessage" and event.valid:
        # Count the event without touching its free text.
        segment.errors += 1
      elif kind == "selfdriveState":
        alert = event.selfdriveState
        status = str(alert.alertStatus) if event.valid else None
        alert_type = alert.alertType if status in ("userPrompt", "critical") else ""
        segment.alerts.append((mono, status, alert_type))
      elif kind in ("gpsLocation", "gpsLocationExternal"):
        point = _coordinates(getattr(event, kind)) if event.valid else None
        segment.fixes[kind].append((mono, point))
  if not end_seen:
    raise _IncompleteLog
  return segment


def _read_segment(folder, number, budget, schema, zstd):
  if not budget.available() or _locked(folder):
    raise _IncompleteLog
  budget.segments -= 1
  flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
  with os.fdopen(os.open(folder / "qlog.zst", flags), "rb") as source:
    before = os.fstat(source.fileno())
    compressed_limit = min(_MAX_COMPRESSED_FILE, budget.compressed)
    if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= compressed_limit:
      raise _IncompleteLog
    budget.compressed -= before.st_size
    raw_limit = min(_MAX_RAW_FILE, budget.raw)
    # Read at most the original bytes even if a just-unlocked producer is still flushing.
    compressed = source.read(before.st_size)
    after = os.fstat(source.fileno())
    if len(compressed) != before.st_size or before.st_size != after.st_size or before.st_mtime_ns != after.st_mtime_ns or _locked(folder):
      raise _IncompleteLog
    with zstd.ZstdDecompressor(max_window_size=_MAX_RAW_FILE).stream_reader(compressed) as reader:
      raw = reader.read(raw_limit + 1)
    budget.raw -= len(raw)
    if len(raw) > raw_limit:
      raise _IncompleteLog
  return _decode(raw, schema, number, budget.deadline)


@dataclass
class _Summary:
  distance: float = 0
  speed_time: float = 0
  warnings: int = 0
  errors: int = 0
  critical: int = 0
  saw_alerts: bool = False
  speeds: tuple | None = None
  alert: tuple | None = None
  point_time: int = 0
  gps_source: str | None = None
  lines: list = field(default_factory=list)

  def break_gps(self):
    if self.lines and self.lines[-1]:
      self.lines.append([])
    self.point_time = 0

  def gap(self):
    self.speeds = None
    self.alert = None
    self.break_gps()

  def add(self, segment):
    for mono, speed in segment.speeds:
      previous = self.speeds
      valid = math.isfinite(speed) and 0 <= speed <= 120
      if previous is not None and valid:
        dt = (mono - previous[0]) / _NS
        if 0 < dt <= 1:
          self.distance += (previous[1] + speed) * dt / 2
          self.speed_time += dt
      self.speeds = (mono, speed) if valid else None

    self.errors += segment.errors
    for mono, status, alert_type in segment.alerts:
      if status is None:
        self.alert = None
        continue
      self.saw_alerts = True
      previous = self.alert
      changed = previous is None or (status, alert_type) != previous[1:] or not 0 < mono - previous[0] <= _NS
      if changed:
        self.warnings += status == "userPrompt"
        self.critical += status == "critical"
      self.alert = (mono, status, alert_type)

    source = max(segment.fixes, key=lambda name: sum(point is not None for _, point in segment.fixes[name]), default=None)
    if source is None or source != self.gps_source:
      self.break_gps()
      self.gps_source = source
    for mono, point in segment.fixes.get(source, ()):
      if point is None or (self.point_time and not 0 < mono - self.point_time <= 3 * _NS):
        self.break_gps()
      if point is not None:
        if not self.lines:
          self.lines.append([])
        self.lines[-1].append(point)
        self.point_time = mono

  def path(self):
    # Reserve room for null separators and retain each line's endpoints where possible.
    lines = [line for line in self.lines if line]
    shortened = len(lines) > (_MAX_POINTS + 1) // 3
    lines = lines[-((_MAX_POINTS + 1) // 3):]
    minimum = sum(min(len(line), 2) for line in lines)
    spare = max(0, _MAX_POINTS - len(lines) + 1 - minimum)
    interior = sum(max(0, len(line) - 2) for line in lines)
    path = []
    for line in lines:
      if path:
        path.append(None)
      if len(line) <= 2:
        path.extend(line)
        continue
      count = min(len(line), 2 + spare * (len(line) - 2) // interior)
      path.extend(line[i * (len(line) - 1) // (count - 1)] for i in range(count))
    return path, shortened


def _summarize(name, folders, tail, budget, schema, zstd, read_errors):
  summary = _Summary()
  partial = not tail.end_of_route
  start = None
  previous_number = -1
  for number, _, folder in folders:
    if not budget.available() and number != folders[-1][0]:
      summary.gap()
      partial = True
      continue
    if number != previous_number + 1:
      summary.gap()
      partial = True
    previous_number = number
    try:
      segment = tail if number == folders[-1][0] else _read_segment(folder, number, budget, schema, zstd)
    except read_errors:
      summary.gap()
      partial = True
      continue
    if number == 0:
      start = segment
    summary.add(segment)
  if start is None or tail.stop < start.start:
    duration = None
    partial = True
  else:
    duration = round((tail.stop - start.start) / _NS, 1)
  if duration is None or summary.speed_time < max(0, duration - 1):
    partial = True
  path, shortened = summary.path()
  # Reject implausible clocks (including devices logging before time sync).
  wall_ms = (start or tail).wall_ms
  if not 1_577_836_800_000 <= wall_ms <= int((time.time() + 86400) * 1000):
    wall_ms = 0
  return {
    "id": sha256(name.encode("ascii")).hexdigest()[:24],
    "time": wall_ms,
    "distanceM": round(summary.distance, 1) if summary.speed_time else None,
    "durationS": duration,
    "avgKph": round(summary.distance / summary.speed_time * 3.6, 1) if summary.speed_time else None,
    "warnings": summary.warnings if summary.saw_alerts else None,
    "critical": summary.critical if summary.saw_alerts else None,
    "errors": summary.errors,
    "path": path,
    "partial": partial or shortened,
  }


def _read_trips(root, schema, zstd, parse_error):
  budget = _Budget()
  read_errors = (OSError, _IncompleteLog, zstd.ZstdError, parse_error)
  try:
    routes, partial = _find_routes(root, budget.deadline)
  except OSError:
    return {"trips": [], "partial": True}
  trips = []
  for name, folders in routes:
    if len(trips) == _MAX_TRIPS:
      break
    if not budget.available():
      partial = True
      break
    folders.sort()
    # A running or uncleanly stopped route can still have closed segments.
    # Check the newest usable segment first and report the covered prefix.
    for index in range(len(folders) - 1, -1, -1):
      number, _, folder = folders[index]
      if _locked(folder):
        continue
      if not budget.available():
        partial = True
        break
      try:
        tail = _read_segment(folder, number, budget, schema, zstd)
      except read_errors:
        partial = True
        continue
      trip = _summarize(name, folders[:index + 1], tail, budget, schema, zstd, read_errors)
      trip["partial"] |= index != len(folders) - 1
      trips.append(trip)
      break
  return {"trips": trips, "partial": partial or any(trip["partial"] for trip in trips)}


def read_trips() -> dict:
  """Read completed loggerd segments on demand with no filesystem writes."""
  try:
    import capnp
    import zstandard
    from openpilot.cereal import log
    from openpilot.system.hardware.hw import Paths
  except (ImportError, OSError):
    return {"trips": [], "partial": True}
  return _read_trips(Paths.log_root(), log.Event, zstandard, capnp.KjException)
