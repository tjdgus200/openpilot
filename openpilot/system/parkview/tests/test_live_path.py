"""The mobile protocol with a real VisionIPC publisher and the native battery decoder."""
import asyncio
import io
import os
import time
from types import SimpleNamespace as NS

from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

from openpilot.system.parkview import camera, config, server, status


def test_low_power_http_video_and_gear_exit(tmp_path, monkeypatch):
  from msgq.visionipc import VisionIpcServer, VisionStreamType

  async def exercise():
    runtime = tmp_path / "runtime"
    monkeypatch.setattr(camera, "_LEASE_DIR", runtime)
    monkeypatch.setattr(camera, "_LEASE_FILE", runtime / "camera.lease")
    ipc_name = f"park-http-{os.getpid()}"
    publisher = VisionIpcServer(ipc_name)
    streams = {"driver": VisionStreamType.VISION_STREAM_DRIVER, "road": VisionStreamType.VISION_STREAM_ROAD,
               "wide": VisionStreamType.VISION_STREAM_WIDE_ROAD}
    # Full-HD NV12 source frames exercise the production downsample/JPEG path.
    width, height = 1920, 1080
    for stream in streams.values():
      publisher.create_buffers(stream, 3, width, height)
    publisher.start_listener()
    parked = True
    def sample():
      now = time.monotonic_ns()
      return {"now_ns": now, "services": {"deviceState": {"valid": True, "log_mono_time": now,
              "data": NS(started=False, pv5ParkOffroad=parked, pv5ParkWakePending=not parked)}}}
    viewer = server.Viewer(lambda: status.StatusReader(sample), lambda: camera.CameraReader(vipc_name=ipc_name),
                           connection_allowed=lambda: True)  # Model the current manager grant while the source revokes Park.
    owner = config.OwnerStore(tmp_path / "owner")
    origin = "https://park.unit.ts.net:8443"
    with owner.locked():
      key = owner.rotate({"transport": "serve", "origin": origin, "owner": "pv5"})
    headers = {"Tailscale-User-Login": "pv5", "Origin": origin}
    client = TestClient(TestServer(server.app_for(owner, viewer)))
    await client.start_server()
    try:
      pair = await client.post("/api/pair", headers=headers, json={"key": key})
      headers["Cookie"] = f"{server.COOKIE}={pair.cookies[server.COOKIE].value}"
      overview = await client.get("/api/status", headers=headers)
      assert (await overview.json())["mode"] == "low_power" and not camera.camera_lease_active()
      for lens, luminance in (("road", 180), ("driver", 70), ("wide", 120)):
        start = await client.post("/api/view", headers=headers, json={"camera": lens})
        token = (await start.json())["view"]
        assert camera.camera_lease_lens() == lens
        path = "/api/frame?view=" + token
        assert (await client.get(path, headers=headers)).status == 204
        y_bytes, uv_bytes = width * height, width * height // 2
        frame_luma = bytes([luminance]) * y_bytes + bytes([128]) * uv_bytes
        next_luminance = luminance // 2
        next_frame = bytes([next_luminance]) * y_bytes + bytes([128]) * uv_bytes
        publisher.send(streams[lens], frame_luma, frame_id=1,
                       timestamp_eof=time.clock_gettime_ns(time.CLOCK_BOOTTIME))
        first = None
        for _ in range(5):
          await asyncio.sleep(0.02)
          first = await client.get(path, headers=headers)
          if first.status == 200:
            break
        assert first is not None and first.status == 200 and first.content_type == "image/jpeg"
        first_image = Image.open(io.BytesIO(await first.read()))
        assert first_image.size == (960, 540) and abs(first_image.getpixel((480, 270))[0] - luminance) <= 3

        # Deliver a distinct second source frame immediately, within 300 ms.
        # The old Viewer gate returned 204 here even though VisionIPC had a new frame.
        capture_clock = time.monotonic()
        publisher.send(streams[lens], next_frame, frame_id=2,
                       timestamp_eof=time.clock_gettime_ns(time.CLOCK_BOOTTIME))
        second = None
        for _ in range(5):
          second = await client.get(path, headers=headers)
          if second.status == 200:
            break
          await asyncio.sleep(0.02)
        assert second is not None and second.status == 200 and second.content_type == "image/jpeg"
        assert time.monotonic() - capture_clock < 0.30, "distinct fresh frame was delayed by the old ~300 ms gate"
        second_image = Image.open(io.BytesIO(await second.read()))
        assert second_image.size == (960, 540) and abs(second_image.getpixel((480, 270))[0] - next_luminance) <= 3
      parked = False
      assert (await client.get(path, headers=headers)).status == 409
      assert not camera.camera_lease_active()
      assert camera.camera_lease_lens() is None
    finally:
      await client.close()

  asyncio.run(exercise())


def test_existing_decoder_fields_are_readable_by_phone():
  src = status._new_battery_publisher()
  # Feed the original parked decoder via its passive socket interface.
  v, c = bytearray(32), bytearray(32)
  v[13:15] = (4000).to_bytes(2, "little")
  v[10] = 150
  c[8:10] = (-75).to_bytes(2, "little", signed=True)
  now = time.clock_gettime_ns(time.CLOCK_BOOTTIME) / 1e9
  frames = [NS(src=0, address=address, dat=bytes(data)) for address, data in [(0x235, v), (0x2FA, c)]]
  events = iter([NS(valid=True, logMonoTime=round((now + .001) * 1e9), can=frames)])
  src._can_connection = (NS(recv_one_or_none=lambda sock: next(events, None)), object())
  packet = src.parked_can(now, clock=lambda: now + .01)
  group = status._battery_group(packet, None, int(now * 1e9), 400., .01, -7.5, .01)
  values = {i["label"].split(" (", 1)[0]: i["value"] for i in group["items"]}
  assert values["배터리 잔량"] == "75.0%"
  assert values["팩 전력"] == "-3.00 kW"
  assert values["팩 전류"] == "-7.5 A"


def test_parked_phone_status_decodes_climate_and_holds_it_after_park_exit():
  from binascii import crc_hqx
  from openpilot.system.parkview.tests.test_status import BOOT, base, event

  def frame(address, payload):
    xor = 0x5F29 if address == 0x382 else 0x9F5B
    payload[:2] = (crc_hqx(payload[2:] + address.to_bytes(2, "little"), 0) ^ xor).to_bytes(2, "little")
    return NS(src=0, address=address, dat=bytes(payload))

  raw = base()
  hvac, blower = bytearray(32), bytearray(32)
  hvac[5], hvac[21], hvac[27] = 133, 96, 3 << 2
  blower[21] = 5
  blower[16:18] = (1544).to_bytes(2, "little")
  blower[18:20] = (1538).to_bytes(2, "little")
  blower[20] = 124
  cabin = bytearray(32)
  cabin[21] = 131
  recirc = bytearray(8)
  recirc[6] = 2 << 2
  frames = [frame(0x145, hvac), frame(0x31A, blower), frame(0x1B0, cabin), frame(0x382, recirc)]
  src = status._new_battery_publisher()
  events = iter([NS(valid=True, logMonoTime=BOOT, can=frames)])
  src._can_connection = (NS(recv_one_or_none=lambda sock: next(events, None)), object())
  reader = status.StatusReader(lambda: raw, battery_factory=lambda: src)
  from unittest.mock import patch
  with patch.object(status, "_boot_time_ns", return_value=BOOT):
    first = reader.snapshot(details=True)
  def item(snapshot, label):
    climate = next(group for group in snapshot["groups"] if group["title"] == "공조·열관리")
    return next(row for row in climate["items"] if row["label"].split(" (")[0] == label)
  assert first["parked"] and item(first, "실내 공조 상태 추정")["value"] == "켜짐"
  assert item(first, "송풍 단계 추정")["value"] == "3단"
  assert item(first, "송풍기 부하 지표 추정")["value"] == "5"
  assert item(first, "외기 온도 추정")["value"] == "8.0 °C"
  assert item(first, "실내 온도 추정")["value"] == "25.5 °C"
  assert item(first, "공기 유입 모드 추정")["value"] == "외기 유입"
  assert item(first, "송풍 목표 원시 카운트")["value"] == "1544"
  assert item(first, "송풍 실제 원시 카운트")["value"] == "1538"
  assert item(first, "공조 제어기 전압 추정")["value"] == "12.4 V"
  raw["services"]["carState"] = event(NS(gearShifter="drive"))
  raw["boot_ns"] += 90_000_000_000
  exited = reader.snapshot(details=True)
  assert not exited["parked"] and item(exited, "실내 공조 상태 추정")["value"] == "켜짐"
  assert "90.0초 전" in item(exited, "실내 공조 상태 추정")["label"]
  reader.close()


def test_current_car_params_arrive_after_first_phone_poll(monkeypatch):
  from openpilot.cereal import car, messaging
  from openpilot.common import params

  cp = car.CarParams.new_message(brand="hyundai", carFingerprint="KIA_PV5")
  records = iter([None, cp.to_bytes()])
  monkeypatch.setattr(params, "Params", lambda: NS(get=lambda key: next(records)))

  class Bus(dict):
    def __init__(self, names):
      super().__init__((name, NS()) for name in names)
      self["deviceState"] = NS(started=True, startedMonoTime=99)
      self.valid = {name: name == "deviceState" for name in names}
      self.logMonoTime = dict.fromkeys(names, 0)

    def update(self, timeout):
      pass

  monkeypatch.setattr(messaging, "SubMaster", Bus)
  reader = status.StatusReader()
  assert reader._read_live()["car_params"] is None
  assert status._is_pv5(reader._read_live()["car_params"])


def test_wait_for_private_address_on_startup(monkeypatch):
  import errno

  async def run():
    options = {"bind": "192.168.1.21", "transport": "direct", "origin": "https://192.168.1.21:8443", "owner": ""}
    store = NS(root=server.Path("/test"), read=lambda: options)
    monkeypatch.setattr(server.ssl, "SSLContext", lambda _: NS(load_cert_chain=lambda path: None))
    monkeypatch.setattr(camera, "clear_camera_lease", lambda: None)
    attempts, delays = [], []
    listening = asyncio.Event()
    original_sleep = asyncio.sleep

    class Site:
      def __init__(self, _runner, bind, port, ssl_context):
        assert ssl_context is not None
        attempts.append((bind, port))

      async def start(self):
        if len(attempts) == 1:
          raise OSError(errno.EADDRNOTAVAIL, "interface starting")
        listening.set()

      async def stop(self):
        pass

    async def sleep(delay):
      delays.append(delay)
      await original_sleep(0)

    monkeypatch.setattr(server.web, "TCPSite", Site)
    monkeypatch.setattr(server.asyncio, "sleep", sleep)
    viewer = server.Viewer(connection_allowed=lambda: True)
    task = asyncio.create_task(server.run_owner(store, viewer))
    try:
      await asyncio.wait_for(listening.wait(), timeout=2)
      assert attempts == [(options["bind"], config.PUBLIC_PORT)] * 2 and delays == [5]
    finally:
      task.cancel()
      await asyncio.gather(task, return_exceptions=True)

  asyncio.run(run())
