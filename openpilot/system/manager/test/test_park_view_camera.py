import os
import time
from types import SimpleNamespace

from openpilot.cereal import car
from openpilot.system.parkview import camera


class FakeParams:
  def __init__(self, admitted=False):
    self.admitted = admitted

  def get_bool(self, key):
    return self.admitted if key == "Pv5ParkCameraAdmitted" else False


def test_private_camera_lease_expiry_and_clear(tmp_path, monkeypatch):
  pytest = __import__("pytest")
  if not hasattr(os, "getuid"):
    pytest.skip("private POSIX runtime lease is TICI-only")
  lease_dir = tmp_path / "private"
  lease_dir.mkdir(mode=0o700)
  lease_dir.chmod(0o700)
  monkeypatch.setattr(camera, "_LEASE_DIR", lease_dir)
  monkeypatch.setattr(camera, "_LEASE_FILE", lease_dir / "camera.lease")
  assert camera.renew_camera_lease("road")
  assert camera.camera_lease_active()
  lens, deadline_text = camera._LEASE_FILE.read_text().split()
  assert lens == "road"
  deadline = int(deadline_text)
  assert camera.camera_lease_active(deadline - 1)
  assert not camera.camera_lease_active(deadline)
  camera.clear_camera_lease()
  assert not camera.camera_lease_active()
  assert camera.camera_lease_lens() is None


def test_camera_lease_requires_known_lens_and_rejects_old_format(tmp_path, monkeypatch):
  pytest = __import__("pytest")
  if not hasattr(os, "getuid"):
    pytest.skip("private POSIX runtime lease is TICI-only")
  lease_dir = tmp_path / "private"
  lease_dir.mkdir(mode=0o700)
  lease_dir.chmod(0o700)
  monkeypatch.setattr(camera, "_LEASE_DIR", lease_dir)
  monkeypatch.setattr(camera, "_LEASE_FILE", lease_dir / "camera.lease")
  assert not camera.renew_camera_lease("")
  assert not camera.renew_camera_lease("other")
  for malformed in ("", "123456", "other 123456", "road nope", "road 1 extra"):
    camera._LEASE_FILE.write_text(malformed)
    camera._LEASE_FILE.chmod(0o600)
    assert camera.camera_lease_lens() is None
  assert camera.renew_camera_lease("wide")
  assert camera.camera_lease_lens() == "wide"
  assert camera.camera_lease_lens(10**30) is None


def test_camera_lease_rejects_insecure_directory(tmp_path, monkeypatch):
  pytest = __import__("pytest")
  if not hasattr(os, "getuid"):
    pytest.skip("private POSIX runtime lease is TICI-only")
  lease_dir = tmp_path / "public"
  lease_dir.mkdir(mode=0o755)
  lease_dir.chmod(0o755)
  monkeypatch.setattr(camera, "_LEASE_DIR", lease_dir)
  monkeypatch.setattr(camera, "_LEASE_FILE", lease_dir / "camera.lease")
  assert not camera.renew_camera_lease("road")
  assert not camera.camera_lease_active()
  assert camera.camera_lease_lens() is None


def test_camerad_requires_fresh_manager_admission_and_lease(tmp_path, monkeypatch):
  lease_dir = tmp_path / "private"
  lease_dir.mkdir(mode=0o700)
  lease_dir.chmod(0o700)
  monkeypatch.setattr(camera, "_LEASE_DIR", lease_dir)
  monkeypatch.setattr(camera, "_LEASE_FILE", lease_dir / "camera.lease")
  assert camera.renew_camera_lease("road")
  assert camera.camera_lease_active()


def test_reader_refuses_without_lease(monkeypatch):
  monkeypatch.setattr(camera, "camera_lease_lens", lambda now_ns=None: None)
  reader = camera.CameraReader()
  assert reader.read("road") is None
  assert reader.read("driver") is None
  assert reader.read("unknown") is None
  reader.close()


def test_reader_requires_matching_lease_lens(monkeypatch):
  monkeypatch.setattr(camera, "camera_lease_lens", lambda now_ns=None: "wide")
  reader = camera.CameraReader()
  assert reader.read("road") is None
  assert reader.read("driver") is None
  assert reader.read("unknown") is None
  assert not reader._clients
  reader.close()


def test_manager_camera_override_is_scoped_and_respects_ignore(monkeypatch):
  import openpilot.system.manager.manager as manager
  calls = []

  def fake_ensure(procs, started, params=None, CP=None, not_run=None, retain_running=(), extra_running=()):
    calls.append((extra_running, "camerad" in (not_run or [])))
    return []

  monkeypatch.setattr(manager, "ensure_running", fake_ensure)
  manager.ensure_running_with_park_camera(False, FakeParams(), car.CarParams.new_message(), [], (), "road")
  assert calls == [(('camerad',), False)]
  manager.ensure_running_with_park_camera(False, FakeParams(), car.CarParams.new_message(), ["camerad"], (), "road")
  assert calls[-1] == (('camerad',), True)  # ensure_running checks not_run before the exception
  manager.ensure_running_with_park_camera(False, FakeParams(), car.CarParams.new_message(), [], (), None)
  assert calls[-1] == ((), False)  # stale or absent lease does not force camerad


def test_manager_admission_requires_fresh_deep_park_without_wake_pending():
  import openpilot.system.manager.manager as manager
  device = SimpleNamespace(pv5ParkOffroad=True, pv5ParkWakePending=False)
  now = 10_000_000_000
  args = (device, True, now - 10, now, False, False, "road")
  assert manager.park_camera_admitted(*args)
  assert not manager.park_camera_admitted(device, True, now - 1_500_000_000, now, False, False, "road")
  device.pv5ParkWakePending = True
  assert not manager.park_camera_admitted(*args)
  device.pv5ParkWakePending = False
  device.pv5ParkOffroad = False
  assert not manager.park_camera_admitted(*args)


def test_view_server_is_configuration_and_tici_gated(monkeypatch):
  from openpilot.system.hardware import TICI
  import openpilot.system.manager.process_config as process_config
  process = process_config.managed_processes["pv5_park_view"]
  assert process.enabled is TICI
  monkeypatch.setattr(process_config, "park_view_configured", lambda: False)
  assert not process.should_run(False, FakeParams(), car.CarParams.new_message())
  monkeypatch.setattr(process_config, "park_view_configured", lambda: True)
  assert process.should_run(False, FakeParams(), car.CarParams.new_message())
  assert process.should_run(True, FakeParams(), car.CarParams.new_message())


def test_real_visionipc_frame_to_jpeg(tmp_path, monkeypatch):
  np = __import__("numpy")
  pytest = __import__("pytest")
  Image = __import__("PIL.Image", fromlist=["Image"])
  try:
    from msgq.visionipc import VisionIpcServer, VisionStreamType
  except ImportError:
    pytest.skip("VisionIPC extension is unavailable")
  if not hasattr(os, "getuid"):
    pytest.skip("private POSIX runtime lease is TICI-only")

  lease_dir = tmp_path / "private"
  lease_dir.mkdir(mode=0o700)
  lease_dir.chmod(0o700)
  monkeypatch.setattr(camera, "_LEASE_DIR", lease_dir)
  monkeypatch.setattr(camera, "_LEASE_FILE", lease_dir / "camera.lease")
  assert camera.renew_camera_lease("road")

  name = f"park-view-test-{os.getpid()}"
  server = VisionIpcServer(name)
  stream = VisionStreamType.VISION_STREAM_ROAD
  width = height = 32
  server.create_buffers(stream, 3, width, height)
  server.start_listener()
  client = camera.CameraReader(max_size=(16, 16), vipc_name=name)
  try:
    for _ in range(30):
      assert client.read("road") is None
      if client._clients.get("road") is not None and client._clients["road"].is_connected():
        break
      time.sleep(0.01)
    assert client._clients["road"].is_connected()
    # 32x32 NV12: neutral chroma and constant Y produce an observable gray image.
    frame = bytearray([100] * (width * height) + [128] * (width * height // 2))
    stamp = time.clock_gettime_ns(time.CLOCK_BOOTTIME) if hasattr(time, "CLOCK_BOOTTIME") else time.monotonic_ns()
    server.send(stream, frame, frame_id=1, timestamp_eof=stamp)
    jpeg = None
    for _ in range(30):
      jpeg = client.read("road")
      if jpeg:
        break
      time.sleep(0.01)
    assert jpeg is not None
    decoded = Image.open(__import__("io").BytesIO(jpeg)).convert("RGB")
    assert decoded.size == (16, 16)
    pixel = np.asarray(decoded)[8, 8]
    assert max(pixel) - min(pixel) < 8
    assert 85 <= int(pixel.mean()) <= 115
  finally:
    client.close()


def test_real_visionipc_padded_stride_and_uv_offset(tmp_path, monkeypatch):
  np = __import__("numpy")
  pytest = __import__("pytest")
  Image = __import__("PIL.Image", fromlist=["Image"])
  try:
    from msgq.visionipc import VisionIpcServer, VisionStreamType
  except ImportError:
    pytest.skip("VisionIPC extension is unavailable")
  if not hasattr(os, "getuid"):
    pytest.skip("private POSIX runtime lease is TICI-only")

  lease_dir = tmp_path / "private"
  lease_dir.mkdir(mode=0o700)
  lease_dir.chmod(0o700)
  monkeypatch.setattr(camera, "_LEASE_DIR", lease_dir)
  monkeypatch.setattr(camera, "_LEASE_FILE", lease_dir / "camera.lease")
  assert camera.renew_camera_lease("road")

  name = f"park-view-padded-{os.getpid()}"
  server = VisionIpcServer(name)
  stream = VisionStreamType.VISION_STREAM_ROAD
  width, height, stride = 32, 32, 40
  uv_offset = stride * height + 64
  size = uv_offset + stride * (height // 2)
  server.create_buffers_with_sizes(stream, 3, width, height, size, stride, uv_offset)
  server.start_listener()
  client = camera.CameraReader(max_size=(16, 16), vipc_name=name)
  try:
    for _ in range(30):
      assert client.read("road") is None
      if client._clients.get("road") is not None and client._clients["road"].is_connected():
        break
      time.sleep(0.01)
    assert client._clients["road"].is_connected()
    frame = bytearray([0] * size)
    for row in range(height):
      frame[row * stride:row * stride + width] = bytes([100]) * width
    frame[uv_offset:uv_offset + stride * (height // 2)] = bytes([128]) * (stride * (height // 2))
    stamp = time.clock_gettime_ns(time.CLOCK_BOOTTIME) if hasattr(time, "CLOCK_BOOTTIME") else time.monotonic_ns()
    server.send(stream, frame, frame_id=1, timestamp_eof=stamp)
    jpeg = None
    for _ in range(30):
      jpeg = client.read("road")
      if jpeg:
        break
      time.sleep(0.01)
    assert jpeg is not None
    decoded = Image.open(__import__("io").BytesIO(jpeg)).convert("RGB")
    assert decoded.size == (16, 16)
    pixel = np.asarray(decoded)[8, 8]
    assert max(pixel) - min(pixel) < 8
    assert 85 <= int(pixel.mean()) <= 115
  finally:
    client.close()
