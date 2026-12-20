"""Park View VisionIPC retry regressions for cold and restarted publishers."""
from __future__ import annotations

import asyncio
import builtins
import gc
import os
import socket
import sys
import threading
import time
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from openpilot.system.parkview import camera


class FakeClock:
  def __init__(self):
    self.boot_ns = 20_000_000_000
    self.monotonic = 5.0

  def advance(self, seconds):
    self.boot_ns += int(seconds * 1e9)
    self.monotonic += seconds


class FakeClient:
  instances = []
  initial_connect_results = []
  connect_callback = None

  def __init__(self, _name, _stream, _conflate):
    self.connected = False
    self.num_buffers = 0
    self.timestamp_eof = 0
    self.frame_id = 0
    self.connect_results = list(type(self).initial_connect_results)
    self.frames = []
    self.connect_calls = 0
    type(self).instances.append(self)

  def is_connected(self):
    return self.connected

  def connect(self, _blocking):
    self.connect_calls += 1
    connected, buffers = self.connect_results.pop(0) if self.connect_results else (True, 2)
    self.connected = connected
    self.num_buffers = buffers
    if type(self).connect_callback is not None:
      type(self).connect_callback()
    return connected

  def connect_nogil(self, _timeout_ms):
    return self.connect(False)

  def recv(self, timeout_ms=0):
    if not self.frames:
      return None
    self.timestamp_eof, self.frame_id, frame = self.frames.pop(0)
    return frame


class FakeVisionStreamType:
  VISION_STREAM_ROAD = 0
  VISION_STREAM_WIDE_ROAD = 1
  VISION_STREAM_DRIVER = 2


def install_fake_vipc(monkeypatch, clock, lease="road"):
  FakeClient.instances.clear()
  FakeClient.initial_connect_results = []
  FakeClient.connect_callback = None
  package = ModuleType("msgq")
  package.__path__ = []
  vipc = ModuleType("msgq.visionipc")
  vipc.VisionIpcClient = FakeClient
  vipc.VisionStreamType = FakeVisionStreamType
  monkeypatch.setitem(sys.modules, "msgq", package)
  monkeypatch.setitem(sys.modules, "msgq.visionipc", vipc)
  monkeypatch.setattr(camera, "camera_lease_lens", lambda now_ns=None: lease)
  monkeypatch.setattr(camera.time, "monotonic", lambda: clock.monotonic)
  monkeypatch.setattr(camera.time, "monotonic_ns", lambda: clock.boot_ns)
  monkeypatch.setattr(camera.time, "clock_gettime_ns", lambda _clock: clock.boot_ns)


def nv12_frame(luma=90):
  return SimpleNamespace(width=2, height=2, stride=2, uv_offset=4,
                         data=bytes([luma] * 4 + [128, 128]))


@pytest.mark.parametrize("width,height,scale", [(4, 4, 1), (132, 130, 1), (258, 262, 2), (1928, 1208, 3)])
def test_banded_conversion_matches_original_rgb_with_padded_planes(width, height, scale):
  import numpy as np

  rng = np.random.default_rng(335)
  y = rng.integers(0, 256, size=(height, width + 32), dtype=np.uint8)[:, :width]
  uv = rng.integers(0, 256, size=(height // 2, width + 32), dtype=np.uint8)[:, :width]
  ys = y[::scale, ::scale].astype(np.int16)

  def expand(start):
    c = uv[::scale, start::2 * scale].astype(np.int16) - 128
    return np.repeat(np.repeat(c, 2, axis=0), 2, axis=1)[:ys.shape[0], :ys.shape[1]]

  u, v = expand(0), expand(1)
  expected = np.stack((ys + (1.402 * v).astype(np.int16),
                       ys - (0.344 * u + 0.714 * v).astype(np.int16),
                       ys + (1.772 * u).astype(np.int16)), axis=2).clip(0, 255).astype(np.uint8)
  actual = camera._nv12_rgb(y, uv, scale)
  assert actual.dtype == np.uint8
  np.testing.assert_array_equal(actual, expected)


def test_disabled_lens_does_not_create_or_connect_client(monkeypatch):
  clock = FakeClock()
  install_fake_vipc(monkeypatch, clock, lease="road")
  reader = camera.CameraReader()

  assert reader.read("wide") is None
  assert reader._clients == {}
  assert FakeClient.instances == []
  reader.close()


@pytest.mark.parametrize("buffers", [0, 2])
def test_no_parked_camera_frame_does_not_import_image_dependencies(monkeypatch, buffers):
  clock = FakeClock()
  install_fake_vipc(monkeypatch, clock)
  if buffers == 0:
    FakeClient.initial_connect_results = [(True, 0)]
  imports = []
  real_import = builtins.__import__

  def track_image_imports(name, *args, **kwargs):
    if name == "numpy" or name == "PIL" or name.startswith("PIL."):
      imports.append(name)
    return real_import(name, *args, **kwargs)

  monkeypatch.setattr(builtins, "__import__", track_image_imports)
  reader = camera.CameraReader()
  try:
    assert reader.read("road") is None
    assert imports == []
    if buffers == 2:
      assert FakeClient.instances[0].num_buffers == 2
      assert FakeClient.instances[0].frames == []
  finally:
    reader.close()


def test_empty_handshake_retries_same_client_after_cooldown(monkeypatch):
  clock = FakeClock()
  install_fake_vipc(monkeypatch, clock)
  FakeClient.initial_connect_results = [(True, 0), (True, 2)]
  reader = camera.CameraReader()
  try:
    assert reader.read("road") is None
    client = FakeClient.instances[0]
    assert client.connect_calls == 1 and client.is_connected() and client.num_buffers == 0
    assert reader.read("road") is None
    assert client.connect_calls == 1

    clock.advance(camera._CONNECT_RETRY_SECONDS + 0.01)
    assert reader.read("road") is None
    assert client.connect_calls == 2 and client.num_buffers == 2
    client.frames.append((clock.boot_ns + 10_000_000, 1, nv12_frame()))
    clock.advance(0.02)
    assert reader.read("road") is not None
    assert reader._clients["road"] is client
    assert reader.frame_is_fresh("road")
  finally:
    reader.close()


def test_stale_mapping_reconnects_same_client_and_drops_duplicate_frame(monkeypatch):
  clock = FakeClock()
  install_fake_vipc(monkeypatch, clock)
  reader = camera.CameraReader()
  try:
    assert reader.read("road") is None  # establish the native-client stand-in
    client = FakeClient.instances[0]
    client.frames.append((clock.boot_ns + 10_000_000, 7, nv12_frame(80)))
    clock.advance(0.02)
    assert reader.read("road") is not None
    first_eof = client.timestamp_eof

    client.frames.append((first_eof, 7, nv12_frame(80)))
    assert reader.read("road") is None
    assert client.connect_calls == 1

    clock.advance(camera._MAX_AGE_NS * 1e-9 + 0.01)
    assert reader.read("road") is None  # stale mapping triggers reconnect
    assert client.connect_calls == 2
    client.frames.append((clock.boot_ns + 10_000_000, 1, nv12_frame(120)))
    clock.advance(0.02)
    assert reader.read("road") is not None  # new timestamp allows restarted frame IDs
    assert reader._clients["road"] is client
  finally:
    reader.close()


def test_fresh_queued_frame_after_polling_gap_does_not_reimport_buffers(monkeypatch):
  clock = FakeClock()
  install_fake_vipc(monkeypatch, clock)
  reader = camera.CameraReader()
  try:
    assert reader.read("road") is None
    client = FakeClient.instances[0]
    clock.advance(0.02)
    client.frames.append((clock.boot_ns, 1, nv12_frame()))
    assert reader.read("road") is not None

    clock.advance(reader.max_age_ns * 1e-9 + 0.01)
    client.frames.append((clock.boot_ns, 2, nv12_frame()))
    assert reader.read("road") is not None
    assert client.connect_calls == 1
    assert reader.frame_is_fresh("road")

    client.frames.append((clock.boot_ns, 2, nv12_frame()))
    assert reader.read("road") is None
    assert client.connect_calls == 1
  finally:
    reader.close()


def test_freshness_uses_frame_time_after_slow_handshake(monkeypatch):
  clock = FakeClock()
  install_fake_vipc(monkeypatch, clock)
  reader = camera.CameraReader()
  try:
    assert reader.read("road") is None
    client = FakeClient.instances[0]
    client.connected = False  # no live mapping is available before the handshake
    clock.advance(camera._CONNECT_RETRY_SECONDS + 0.01)
    frame_eof = clock.boot_ns + 100_000_000
    client.frames.append((frame_eof, 8, nv12_frame()))
    FakeClient.connect_callback = lambda: clock.advance(0.15)

    assert reader.read("road") is not None
    assert reader.frame_is_fresh("road")
  finally:
    reader.close()


def test_frame_that_ages_during_encode_is_not_returned(monkeypatch):
  from PIL import Image

  clock = FakeClock()
  install_fake_vipc(monkeypatch, clock)
  reader = camera.CameraReader()
  original_save = Image.Image.save
  try:
    assert reader.read("road") is None
    client = FakeClient.instances[0]
    client.frames.append((clock.boot_ns + 10_000_000, 1, nv12_frame()))
    clock.advance(0.02)

    def delayed_save(image, output, *args, **kwargs):
      original_save(image, output, *args, **kwargs)
      clock.advance(reader.max_age_ns * 1e-9 + 0.01)

    monkeypatch.setattr(Image.Image, "save", delayed_save)
    assert reader.read("road") is None
    assert not reader.frame_is_fresh("road")
  finally:
    reader.close()


def test_visionipc_empty_stream_profile_then_publisher_restart(monkeypatch):
  vipc = pytest.importorskip("msgq.visionipc")
  if not hasattr(vipc.VisionIpcClient, "connect_nogil"):
    pytest.skip("VisionIPC extension needs the bounded Park View connect binding")
  monkeypatch.setattr(camera, "camera_lease_lens", lambda now_ns=None: "wide")
  reader = camera.CameraReader(vipc_name=f"park-reconnect-{os.getpid()}-{time.monotonic_ns()}")
  server = None
  replacement = None
  try:
    # The first profile has no wide stream. Native connect succeeds with zero
    # buffers, which must be retried after the publisher restarts in wide mode.
    server = vipc.VisionIpcServer(reader.vipc_name)
    server.create_buffers(vipc.VisionStreamType.VISION_STREAM_ROAD, 2, 2, 2)
    server.start_listener()
    deadline = time.monotonic() + 2.0
    client = None
    while time.monotonic() < deadline:
      assert reader.read("wide") is None
      client = reader._clients.get("wide")
      if client is not None and client.is_connected() and client.num_buffers == 0:
        break
      time.sleep(0.01)
    assert client is not None
    assert client.is_connected() and client.num_buffers == 0

    server = None
    gc.collect()
    replacement = vipc.VisionIpcServer(reader.vipc_name)
    replacement.create_buffers(vipc.VisionStreamType.VISION_STREAM_WIDE_ROAD, 2, 2, 2)
    replacement.start_listener()
    # Allow the listener to bind its local endpoint before the rate-limited retry.
    time.sleep(camera._CONNECT_RETRY_SECONDS + 0.05)
    assert reader.read("wide") is None  # reconnects, then waits for a new frame
    assert reader._clients["wide"] is client
    assert client.num_buffers == 2

    yuv = bytes([110] * 4 + [128, 128])
    replacement.send(vipc.VisionStreamType.VISION_STREAM_WIDE_ROAD, yuv, frame_id=3,
                     timestamp_eof=time.clock_gettime_ns(time.CLOCK_BOOTTIME))
    image = None
    deadline = time.monotonic() + 0.5
    while image is None and time.monotonic() < deadline:
      image = reader.read("wide")
      if image is None:
        time.sleep(0.01)
    assert image is not None
    assert reader.frame_is_fresh("wide")
    reader.close()
    replacement = None
    gc.collect()
  finally:
    reader.close()
    if server is not None:
      server = None
      gc.collect()
    if replacement is not None:
      replacement = None
      gc.collect()


def test_native_fd_handshake_timeout_releases_gil_and_recovers(monkeypatch):
  vipc = pytest.importorskip("msgq.visionipc")
  if not hasattr(vipc.VisionIpcClient, "connect_nogil"):
    pytest.skip("VisionIPC extension needs the bounded Park View connect binding")
  if os.name != "posix" or not hasattr(socket, "SOCK_SEQPACKET"):
    pytest.skip("native VisionIPC delayed-listener fixture requires Unix seqpacket sockets")

  name = f"camera-{time.monotonic_ns()}"
  monkeypatch.setattr(camera, "camera_lease_lens", lambda now_ns=None: "road")
  prefix = os.environ.get("OPENPILOT_PREFIX")
  socket_name = f"{prefix}_" if prefix else ""
  socket_path = Path("/tmp") / f"{socket_name}visionipc_{name}"
  listener = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
  listener.bind(str(socket_path))
  listener.listen(1)
  accepted = threading.Event()

  def delay_fd_reply():
    conn, _ = listener.accept()
    accepted.set()
    try:
      conn.recv(16)  # stream selection request; intentionally never send FDs
      time.sleep((camera._CONNECT_TIMEOUT_MS + 150) / 1000)
    finally:
      conn.close()

  peer = threading.Thread(target=delay_fd_reply, daemon=True)
  peer.start()
  reader = camera.CameraReader(vipc_name=name)
  replacement = None
  try:
    async def connect_while_loop_is_live():
      loop = asyncio.get_running_loop()
      job = asyncio.create_task(asyncio.to_thread(reader.read, "road"))
      deadline = loop.time() + 1.0
      while not accepted.is_set() and loop.time() < deadline:
        await asyncio.sleep(0.005)
      assert accepted.is_set(), "native client did not reach the delayed FD listener"
      sleep_started = loop.time()
      await asyncio.sleep(0.05)
      assert loop.time() - sleep_started < 0.20, "native connect held the Python GIL"
      assert not job.done(), "delayed listener unexpectedly replied before the native timeout"
      result = await job
      assert result is None

    asyncio.run(connect_while_loop_is_live())
    assert peer.is_alive()
    listener.close()
    peer.join(timeout=1.0)

    replacement = vipc.VisionIpcServer(name)
    replacement.create_buffers(vipc.VisionStreamType.VISION_STREAM_ROAD, 2, 2, 2)
    replacement.start_listener()
    time.sleep(camera._CONNECT_RETRY_SECONDS + 0.05)
    deadline = time.monotonic() + 1.0
    client = reader._clients["road"]
    while time.monotonic() < deadline and client.num_buffers == 0:
      assert reader.read("road") is None
      time.sleep(0.01)
    assert client.num_buffers == 2

    replacement.send(vipc.VisionStreamType.VISION_STREAM_ROAD, bytes([100] * 4 + [128, 128]), frame_id=9,
                     timestamp_eof=time.clock_gettime_ns(time.CLOCK_BOOTTIME))
    image = None
    deadline = time.monotonic() + 0.5
    while image is None and time.monotonic() < deadline:
      image = reader.read("road")
      if image is None:
        time.sleep(0.01)
    assert image is not None
    assert reader.frame_is_fresh("road")
  finally:
    reader.close()
    listener.close()
    peer.join(timeout=1.0)
    if replacement is not None:
      replacement = None
      gc.collect()


def test_old_native_extension_fails_closed_without_blocking_connect(monkeypatch):
  clock = FakeClock()
  install_fake_vipc(monkeypatch, clock)

  class LegacyClient:
    instances = []

    def __init__(self, *_args):
      self.connect_calls = 0
      self.connected = False
      self.num_buffers = 0
      type(self).instances.append(self)

    def is_connected(self):
      return self.connected

    def connect(self, _blocking):
      self.connect_calls += 1
      raise AssertionError("legacy GIL-holding connect must not be called")

  legacy = ModuleType("msgq.visionipc")
  legacy.VisionIpcClient = LegacyClient
  legacy.VisionStreamType = FakeVisionStreamType
  monkeypatch.setitem(sys.modules, "msgq.visionipc", legacy)
  reader = camera.CameraReader()
  try:
    assert reader.read("road") is None
    assert LegacyClient.instances[0].connect_calls == 0
  finally:
    reader.close()
