import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from openpilot.system.parkview import trips


_WALL_MS = 1_700_000_000_000
_ROUTE = "00000010--abcdef0123"
_NS = 1_000_000_000


class _Event(SimpleNamespace):
  def which(self):
    return self.kind


class _SyntheticSchema:
  @staticmethod
  def read_multiple_bytes(raw):
    for kind, mono, value in json.loads(raw):
      yield _Event(kind=kind, logMonoTime=mono, valid=True, **{kind: SimpleNamespace(**value)})


class _SyntheticZstd:
  ZstdError = OSError

  @staticmethod
  def ZstdDecompressor(max_window_size):
    assert max_window_size > 0
    return SimpleNamespace(stream_reader=io.BytesIO)


def _events(number=0, end="endOfRoute"):
  t = (1 + 4 * number) * _NS
  return [
    ("initData", 0, {"wallTimeNanos": _WALL_MS * 1_000_000}),
    ("sentinel", t, {"type": "startOfRoute" if number == 0 else "startOfSegment"}),
    ("carState", t, {"vEgo": 10}),
    ("selfdriveState", t, {"alertType": "privateAlertName", "alertStatus": "userPrompt"}),
    ("gpsLocationExternal", t, {"latitude": 37.22, "longitude": 127.11, "hasFix": True, "horizontalAccuracy": 5}),
    ("carState", t + _NS, {"vEgo": 20}),
    ("selfdriveState", t + _NS, {"alertType": "privateAlertName", "alertStatus": "userPrompt"}),
    ("gpsLocationExternal", t + _NS, {"latitude": 37.22, "longitude": 127.11, "hasFix": False, "horizontalAccuracy": 5}),
    ("carState", t + 2 * _NS, {"vEgo": 10}),
    ("selfdriveState", t + 2 * _NS, {"alertType": "privateAlertName", "alertStatus": "critical"}),
    ("gpsLocationExternal", t + 2 * _NS, {"latitude": 37.23, "longitude": 127.12, "hasFix": True, "horizontalAccuracy": 5}),
    ("carState", t + 3 * _NS, {"vEgo": 10}),
    ("sentinel", t + 3 * _NS, {"type": end}),
  ]


class TestTrips(unittest.TestCase):
  def setUp(self):
    directory = tempfile.TemporaryDirectory()
    self.addCleanup(directory.cleanup)
    self.root = Path(directory.name)

  def _folder(self, number, name=_ROUTE):
    folder = self.root / f"{name}--{number}"
    folder.mkdir()
    return folder

  def _write(self, events, number=0, name=_ROUTE):
    folder = self._folder(number, name)
    (folder / "qlog.zst").write_text(json.dumps(events), encoding="ascii")
    return folder

  def _read(self):
    return trips._read_trips(self.root, _SyntheticSchema, _SyntheticZstd, ValueError)

  def test_report_is_stable_and_minimal(self):
    self._write(_events())
    result = self._read()
    self.assertEqual(result, self._read())
    self.assertFalse(result["partial"])
    [trip] = result["trips"]
    self.assertNotIn("privateAlertName", json.dumps(result))
    self.assertNotIn(_ROUTE, json.dumps(result))
    self.assertEqual(trip["errors"], 0)
    self.assertEqual(trip["time"], _WALL_MS)
    self.assertEqual(trip["durationS"], 3)
    self.assertEqual(trip["distanceM"], 40)
    self.assertEqual(trip["avgKph"], 48)
    self.assertEqual((trip["warnings"], trip["critical"]), (1, 1))
    self.assertEqual(trip["path"], [[37.22, 127.11], None, [37.23, 127.12]])

  def test_active_and_truncated_segments_are_never_used(self):
    self._write(_events(end="endOfSegment"))
    active = self._write(_events(1), 1)
    (active / "rlog.lock").touch()
    first_result = self._read()
    [trip] = first_result["trips"]
    self.assertTrue(first_result["partial"])
    self.assertTrue(trip["partial"])
    self.assertEqual((trip["durationS"], trip["distanceM"]), (3, 40))
    (active / "rlog.lock").unlink()
    (active / "qlog.zst").write_bytes(b"truncated\n")
    self.assertEqual(self._read(), first_result)

  def test_missing_middle_segment_breaks_path_and_speed(self):
    self._write(_events(end="endOfSegment"))
    self._write(_events(2), 2)
    [trip] = self._read()["trips"]
    self.assertTrue(trip["partial"])
    self.assertEqual((trip["durationS"], trip["distanceM"]), (11, 80))
    self.assertEqual(trip["path"].count(None), 3)

  def test_recent_order_uses_logger_counter_even_when_older_directory_changes(self):
    older = self._write(_events(), name="0000000f--abcdef0123")
    newer = self._write(_events(), name="00000010--bbccdd0011")
    os.utime(older, (1700000100, 1700000100))
    os.utime(newer, (1700000000, 1700000000))
    routes, _ = trips._find_routes(self.root, float("inf"))
    self.assertEqual([name for name, _ in routes], ["00000010--bbccdd0011", "0000000f--abcdef0123"])

  def test_limits_and_unavailable_root(self):
    for i in range(12):
      folder = self._write(_events(), name=f"{i:08x}--abcdef0123")
      os.utime(folder, (_WALL_MS / 1000 + i, _WALL_MS / 1000 + i))
    result = self._read()
    self.assertEqual(len(result["trips"]), trips._MAX_TRIPS)
    with patch.object(trips, "_MAX_RAW_FILE", 12):
      self.assertEqual(self._read(), {"trips": [], "partial": True})
    invalid = self.root / "missing"
    self.assertEqual(trips._read_trips(invalid, _SyntheticSchema, _SyntheticZstd, ValueError), {"trips": [], "partial": True})

  def test_many_gps_points_preserve_visible_breaks(self):
    summary = trips._Summary()
    summary.lines = [[[i / 1000, 5] for i in range(180)], [[i / 1000, 9] for i in range(700)]]
    path, shortened = summary.path()
    self.assertLessEqual(len(path), trips._MAX_POINTS)
    self.assertFalse(shortened)
    self.assertEqual(path.count(None), 1)
    self.assertEqual(path[0], [0, 5])
    self.assertEqual(path[-1], [0.699, 9])

  def test_native_zstd_stream_and_truncated_tail(self):
    try:
      import zstandard
    except ImportError as error:
      self.skipTest(str(error))
    folder = self._folder(0)
    path = folder / "qlog.zst"
    # Force a typical logger window and multiple blocks, rather than a tiny single block.
    events = _events()
    for _ in range(2000):
      events.insert(2, ("other", _NS, {"padding": "x" * 128}))
    raw = json.dumps(events).encode("ascii")
    compressor = zstandard.ZstdCompressor(level=10, write_content_size=False)
    compressed = compressor.compress(raw)
    self.assertGreater(zstandard.get_frame_parameters(compressed).window_size, 8192)
    path.write_bytes(compressed)
    result = trips._read_trips(self.root, _SyntheticSchema, zstandard, ValueError)
    self.assertFalse(result["partial"])
    self.assertEqual(result["trips"][0]["distanceM"], 40)
    path.write_bytes(compressed[:-10])
    result = trips._read_trips(self.root, _SyntheticSchema, zstandard, ValueError)
    self.assertEqual(result, {"trips": [], "partial": True})

  def test_native_zstd_capnp_round_trip(self):
    try:
      import capnp
      import zstandard
      from openpilot.cereal import log
    except ImportError as error:
      self.skipTest(str(error))
    serialized = []
    for kind, mono, values in _events():
      message = log.Event.new_message(logMonoTime=mono, valid=True)
      payload = message.init(kind)
      for name, value in values.items():
        setattr(payload, name, value)
      serialized.append(message.to_bytes())
    error = log.Event.new_message(logMonoTime=2 * _NS, valid=True, errorLogMessage="private-error-detail")
    serialized.insert(4, error.to_bytes())
    folder = self._folder(0)
    # loggerd writes streaming frames with no content size in the frame header.
    compressor = zstandard.ZstdCompressor(write_content_size=False)
    (folder / "qlog.zst").write_bytes(compressor.compress(b"".join(serialized)))
    result = trips._read_trips(self.root, log.Event, zstandard, capnp.KjException)
    self.assertFalse(result["partial"])
    [trip] = result["trips"]
    self.assertEqual((trip["distanceM"], trip["warnings"], trip["critical"]), (40, 1, 1))
    self.assertEqual(trip["errors"], 1)
    self.assertNotIn("private-error-detail", json.dumps(result))
    # Exercise the exact production subprocess with only an isolated synthetic log.
    if os.name == "posix":
      import asyncio
      from openpilot.system.parkview import server
      viewer = server.Viewer(connection_allowed=lambda: True)
      with patch.dict(os.environ, {"LOG_ROOT": str(self.root)}):
        self.assertEqual(asyncio.run(server._recent_trips(viewer)), result)


if __name__ == "__main__":
  unittest.main()
