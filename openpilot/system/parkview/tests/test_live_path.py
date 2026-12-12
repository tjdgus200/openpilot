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
    for stream in streams.values():
      publisher.create_buffers(stream, 3, 32, 32)
    publisher.start_listener()
    parked = True
    def sample():
      now = time.monotonic_ns()
      return {"now_ns": now, "services": {"deviceState": {"valid": True, "log_mono_time": now,
              "data": NS(started=False, pv5ParkOffroad=parked, pv5ParkWakePending=not parked)}}}
    viewer = server.Viewer(lambda: status.StatusReader(sample), lambda: camera.CameraReader(vipc_name=ipc_name))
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
        path = "/api/frame?view=" + token
        assert (await client.get(path, headers=headers)).status == 204
        for n in range(1, 6):
          publisher.send(streams[lens], bytes([luminance] * 1024 + [128] * 512),
                         frame_id=n, timestamp_eof=time.clock_gettime_ns(time.CLOCK_BOOTTIME))
          await asyncio.sleep(0.32)
          frame = await client.get(path, headers=headers)
          if frame.status == 200:
            break
        assert frame.status == 200 and frame.content_type == "image/jpeg"
        image = Image.open(io.BytesIO(await frame.read()))
        assert image.size == (32, 32) and abs(image.getpixel((12, 12))[0] - luminance) <= 3
      parked = False
      assert (await client.get(path, headers=headers)).status == 409
      assert not camera.camera_lease_active()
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
  from contextlib import nullcontext
  import errno

  options = {"bind": "192.168.1.21", "transport": "direct", "origin": "https://192.168.1.21:8443", "owner": ""}
  monkeypatch.setattr(config, "OwnerStore", lambda: NS(root=server.Path("/test"), read=lambda: options))
  monkeypatch.setattr(server.ssl, "SSLContext", lambda _: NS(load_cert_chain=lambda path: None))
  monkeypatch.setattr(camera, "clear_camera_lease", lambda: None)
  attempts, delays, serving = [], [], []
  def create(address):
    attempts.append(address)
    if len(attempts) == 1:
      raise OSError(errno.EADDRNOTAVAIL, "interface starting")
    return nullcontext()
  monkeypatch.setattr(server.socket, "create_server", create)
  monkeypatch.setattr(server.time, "sleep", delays.append)
  monkeypatch.setattr(server.web, "run_app", lambda app, **kwargs: serving.append(kwargs))
  server.main()
  assert attempts == [(options["bind"], config.PUBLIC_PORT)] * 2 and delays == [5]
  assert len(serving) == 1 and serving[0]["ssl_context"] is not None
