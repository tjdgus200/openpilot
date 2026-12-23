"""Exercise the HTTP boundary, session transitions and real TLS with local fixtures."""
import asyncio
import base64
import hashlib
import json
import ipaddress
import secrets
import socket
import ssl
import stat
from types import SimpleNamespace

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
import pytest

from openpilot.system.parkview import config, server
from openpilot.system.parkview import audio, status
from openpilot.system.parkview.tests.test_status import base, event


def test_interface_ipv4_decodes_ifreq_address_and_netmask(monkeypatch):
  fcntl = pytest.importorskip("fcntl")
  calls = []
  address = ipaddress.IPv4Address("192.168.43.1")
  netmask = ipaddress.IPv4Address("255.255.255.0")

  def ioctl(_fd, request, ifreq):
    assert ifreq.startswith(b"wlan0\0")
    calls.append(request)
    value = {0x8915: address, 0x891B: netmask}[request]
    return bytes(20) + value.packed + bytes(232)

  monkeypatch.setattr(fcntl, "ioctl", ioctl)
  result = server.interface_ipv4("wlan0")
  assert result == (address, ipaddress.IPv4Network("192.168.43.0/24"))
  assert calls == [0x8915, 0x891B]

  # Public, loopback, and link-local interface addresses remain excluded.
  for value in ("203.0.113.7", "127.0.0.1", "169.254.1.1"):
    address = ipaddress.IPv4Address(value)
    assert server.interface_ipv4("wlan0") is None


class FakeAudioReader:
  def __init__(self, source, mode):
    self.source, self.mode, self.closed = source, mode, False
    self.activations = 0

  def activate(self):
    self.activations += 1

  def read(self):
    self.source.audio_reads += 1
    if self.source.audio_on_read:
      self.source.audio_on_read()
    return self.source.audio_chunk

  def close(self):
    self.closed = True


class Source:
  def __init__(self):
    self.parked = True
    self.reads = []
    self.status_count = 0
    self.leases = 0
    self.lease_lenses = []
    self.cleared = 0
    self.now = 10.
    self.move_in_capture = False
    self.mode = "low_power"
    self.audio_chunk = None
    self.audio_reads = 0
    self.audio_readers = []
    self.audio_on_read = None

  def snapshot(self, details=False, *, admission_only=False):
    self.status_count += 1
    return {"parked": self.parked, "mode": self.mode if self.parked else "unavailable", "groups": []}

  def frame_is_fresh(self, lens):
    return lens in ("driver", "road", "wide")

  def read(self, lens):
    self.reads.append(lens)
    if self.move_in_capture:
      self.parked = False
    return b"fixture-jpeg"

  def close(self):
    pass

  def renew(self, lens):
    self.leases += 1
    self.lease_lenses.append(lens)
    return True

  def clear(self):
    self.cleared += 1

  def make_viewer(self):
    def audio_factory(mode):
      reader = FakeAudioReader(self, mode)
      self.audio_readers.append(reader)
      return reader
    return server.Viewer(lambda: self, lambda: self, self.renew, self.clear, lambda: self.now, audio_factory,
                         connection_allowed=lambda: self.parked)


def test_frame_rechecks_park_without_formatting_status(monkeypatch):
  source = Source()
  data = base()
  observations = []
  render_calls = []
  groups = status._groups

  def read_status():
    observations.append(data["services"]["carState"]["data"].gearShifter)
    return data

  def render(*args, **kwargs):
    render_calls.append(True)
    return groups(*args, **kwargs)

  class Camera:
    def frame_is_fresh(self, lens):
      return source.frame_is_fresh(lens)

    def read(self, lens):
      if source.move_in_capture:
        data["services"]["carState"] = event(SimpleNamespace(gearShifter="drive"))
      return source.read(lens)

    def close(self):
      pass

  monkeypatch.setattr(status, "_groups", render)
  viewer = server.Viewer(lambda: status.StatusReader(read_status), Camera, source.renew, source.clear,
                         lambda: source.now, connection_allowed=lambda: True)

  async def run():
    view = viewer.start("road", "owner")
    assert await viewer.frame(view, "owner") == b"fixture-jpeg"
    source.move_in_capture = True
    with pytest.raises(web.HTTPConflict):
      await viewer.frame(view, "owner")
    assert viewer.view is None
    assert observations == ["park", "park", "park", "park", "drive"]
    assert len(render_calls) == 1  # Camera start, excluding both checks on each response.

  asyncio.run(run())


def test_pairing_and_api(tmp_path):
  async def run():
    source = Source()
    owner = config.OwnerStore(tmp_path / "state")
    origin = "https://park.unit.ts.net:8443"
    with owner.locked():
      key = owner.rotate({"transport": "serve", "origin": origin, "owner": "owner"})
    viewer = source.make_viewer()
    http = TestClient(TestServer(server.app_for(owner, viewer)))
    await http.start_server()
    async def call(method, path, **kwargs):
      return await http.request(method, path, **kwargs)
    identity = {"Tailscale-User-Login": "owner"}
    headers = {**identity, "Origin": origin}
    try:
      assert (await http.get("/")).status == 403
      assert (await http.get("/api/status", headers={"Tailscale-User-Login": "guest"})).status == 403
      assert (await http.get("/api/status", headers=identity)).status == 401
      assert source.status_count == source.leases == 0
      assert (await http.post("/api/pair", json={"key": key}, headers=identity)).status == 403
      assert (await http.post("/api/pair", json={"key": "x"}, headers=headers)).status == 401
      source.parked = False
      assert (await http.get("/", headers=identity)).status == 409
      assert (await http.post("/api/pair", json={"key": key}, headers=headers)).status == 409
      source.parked = True
      paired = await http.post("/api/pair", json={"key": key}, headers=headers)
      assert paired.status == 200
      ck = paired.cookies[server.COOKIE]
      assert ck["secure"] and ck["httponly"] and ck["samesite"] == "Strict"
      assert key not in owner.file.read_text() and ck.value not in owner.file.read_text()
      assert (await http.post("/api/pair", json={"key": key}, headers=headers)).status == 401
      headers["Cookie"] = f"{server.COOKIE}={ck.value}"
      assert (await http.get("/api/status?details=1", headers=headers)).status == 200
      assert source.leases == 0
      assert (await http.get("/api/status", headers={**headers, "Sec-Fetch-Site": "cross-site"})).status == 403
      assert (await http.post("/api/view", headers={**headers, "Origin": "https://elsewhere.invalid"}, json={"camera": "driver"})).status == 403
      assert (await http.post("/api/view", headers=headers, json={"camera": "other"})).status == 400
      for cam in ("driver", "road", "wide"):
        response = await http.post("/api/view", headers=headers, json={"camera": cam})
        assert response.status == 200
        assert source.lease_lenses[-1] == cam
        token = (await response.json())["view"]
        assert (await http.get("/api/frame?view=wrong", headers=headers)).status == 409
        frame = await http.get("/api/frame", params={"view": token}, headers=headers)
        assert source.lease_lenses[-1] == cam
        assert frame.content_type == "image/jpeg" and await frame.read() == b"fixture-jpeg"
        assert frame.headers["Cache-Control"] == "no-store" and source.reads[-1] == cam
        # The server has no artificial frame-rate gate; the camera reader alone
        # decides whether another fresh source frame is available.
        again = await http.get("/api/frame", params={"view": token}, headers=headers)
        assert again.status == 200 and await again.read() == b"fixture-jpeg"
        assert source.reads[-2:] == [cam, cam]
        assert (await http.post("/api/stop", json={"view": "old"}, headers=headers)).status == 204 and viewer.view == token
        assert (await http.post("/api/stop", json={"view": token}, headers=headers)).status == 204
        assert (await http.get("/api/frame", params={"view": token}, headers=headers)).status == 409
      source.parked = False
      assert (await http.get("/api/status?details=1", headers=headers)).status == 409
      assert (await http.post("/api/view", headers=headers, json={"camera": "driver"})).status == 409
      with owner.locked():
        owner.rotate(owner.read())
      assert (await http.get("/api/status", headers=headers)).status == 401
    finally:
      await http.close()
  asyncio.run(run())


def test_owner_revoke_aborts_partial_request_without_opening_status_reader(monkeypatch):
  async def run():
    with socket.socket() as probe:
      probe.bind(("127.0.0.1", 0))
      port = probe.getsockname()[1]
    monkeypatch.setattr(config, "PROXY_PORT", port)
    monkeypatch.setattr(server.camera, "clear_camera_lease", lambda: None)
    origin = "https://park.unit.ts.net:8443"
    state = {"transport": "serve", "origin": origin, "owner": "owner"}
    pair_attempts = []
    store = SimpleNamespace(read=lambda: state, redeem=lambda *args: pair_attempts.append(args))
    started = asyncio.Event()
    original_json = web.Request.json

    async def read_json(request, *args, **kwargs):
      started.set()
      return await original_json(request, *args, **kwargs)

    def unexpected_status_reader():
      pytest.fail("idle listener and pairing should not open a status subscription")

    monkeypatch.setattr(web.Request, "json", read_json)
    parked = True
    viewer = server.Viewer(status_factory=unexpected_status_reader, connection_allowed=lambda: parked)
    worker = asyncio.create_task(server.run_owner(store, viewer))
    writer = None
    try:
      for _ in range(100):
        try:
          reader, writer = await asyncio.open_connection("127.0.0.1", port)
        except OSError:
          await asyncio.sleep(0.02)
        else:
          break
      assert writer is not None
      request_head = [
        "POST /api/pair HTTP/1.1", "Host: localhost", f"Origin: {origin}", "Tailscale-User-Login: owner",
        "Content-Type: application/json", "Content-Length: 99", "", "{",
      ]
      writer.write("\r\n".join(request_head).encode("ascii"))
      await writer.drain()
      await asyncio.wait_for(started.wait(), 2)
      parked = False
      assert await asyncio.wait_for(reader.read(1), 2) == b""
      await asyncio.wait_for(worker, 2)
      assert not pair_attempts and viewer.status is None
    finally:
      if writer is not None:
        writer.close()
        await writer.wait_closed()
      if not worker.done():
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

  asyncio.run(run())


def test_disconnect_expiry_and_shift_after_capture():
  source = Source()
  viewer = source.make_viewer()
  view = viewer.start("driver", "paired")
  source.now += 3
  with pytest.raises(web.HTTPConflict):
    asyncio.run(viewer.frame(view, "paired"))
  assert not source.reads and source.cleared == 1
  view = viewer.start("road", "paired")
  source.move_in_capture = True
  with pytest.raises(web.HTTPConflict):
    asyncio.run(viewer.frame(view, "paired"))
  assert source.reads == ["road"] and source.cleared == 2 and viewer.view is None


def test_frame_requests_are_not_rate_limited_and_lease_renewal_is_bounded():
  source = Source()
  viewer = source.make_viewer()
  view = viewer.start("road", "paired")
  assert source.leases == 1  # Initial lease is live before the first capture.
  assert asyncio.run(viewer.frame(view, "paired")) == b"fixture-jpeg"
  assert asyncio.run(viewer.frame(view, "paired")) == b"fixture-jpeg"
  assert source.reads == ["road", "road"] and source.leases == 1
  source.now += 1.01
  assert asyncio.run(viewer.frame(view, "paired")) == b"fixture-jpeg"
  assert source.leases == 2  # Heartbeat remains well below the 3s camera lease.


def test_authenticated_driver_audio_endpoint_returns_bounded_pcm_and_rejects_other_views(tmp_path):
  async def run():
    source = Source()
    source.mode = "parked"
    owner = config.OwnerStore(tmp_path / "audio-state")
    origin = "https://audio.unit.ts.net:8443"
    with owner.locked():
      key = owner.rotate({"transport": "serve", "origin": origin, "owner": "owner"})
    viewer = source.make_viewer()
    http = TestClient(TestServer(server.app_for(owner, viewer)))
    await http.start_server()
    identity = {"Tailscale-User-Login": "owner"}
    headers = {**identity, "Origin": origin}
    try:
      paired = await http.post("/api/pair", json={"key": key}, headers=headers)
      assert paired.status == 200
      headers["Cookie"] = f"{server.COOKIE}={paired.cookies[server.COOKIE].value}"

      road = await http.post("/api/view", headers=headers, json={"camera": "road"})
      road_view = (await road.json())["view"]
      denied = await http.get("/api/audio", params={"view": road_view}, headers=headers)
      assert denied.status == 409 and not source.audio_readers

      driver = await http.post("/api/view", headers=headers, json={"camera": "driver"})
      view = (await driver.json())["view"]
      assert (await http.get("/api/audio", params={"view": "wrong"}, headers=headers)).status == 409
      assert viewer.view == view and not source.audio_readers

      warming = await http.get("/api/audio", params={"view": view}, headers=headers)
      assert warming.status == 204
      source.audio_chunk = bytes(audio.MAX_CHUNK_BYTES)
      response = await http.get("/api/audio", params={"view": view}, headers=headers)
      assert response.status == 200 and response.content_type == "application/octet-stream"
      assert response.headers["X-Audio-Sample-Rate"] == "16000"
      assert response.headers["X-Audio-Channels"] == "1"
      assert response.headers["X-Audio-Format"] == "pcm_s16le"
      assert len(await response.read()) == audio.MAX_CHUNK_BYTES
      active_reader = source.audio_readers[-1]
      assert active_reader.mode == "parked" and active_reader.activations == 1

      # A stale token cannot stop a still-valid listener or force a new reader.
      assert (await http.get("/api/audio", params={"view": "stale"}, headers=headers)).status == 409
      assert viewer.audio_reader is active_reader and not active_reader.closed
      assert len(source.audio_readers) == 1
    finally:
      await http.close()
  asyncio.run(run())


def test_audio_post_capture_gate_mode_switch_and_direct_stream_release():
  async def run():
    source = Source()
    source.mode = "low_power"
    source.audio_chunk = bytes(audio.MAX_CHUNK_BYTES)
    viewer = source.make_viewer()
    view = viewer.start("driver", "paired")
    assert await viewer.audio(view, "paired") == source.audio_chunk
    direct = source.audio_readers[-1]
    assert direct.mode == "low_power" and not direct.closed

    # A deep-to-normal transition closes direct input before selecting micd.
    source.mode = "parked"
    assert await viewer.audio(view, "paired") == source.audio_chunk
    assert direct.closed
    assert source.audio_readers[-1].mode == "parked"

    # Lost Park admission during capture discards bytes and tears down the view.
    source.mode = "low_power"
    source.audio_on_read = lambda: setattr(source, "parked", False)
    with pytest.raises(web.HTTPConflict):
      await viewer.audio(view, "paired")
    assert viewer.view is None
    assert source.audio_readers[-1].closed
    await viewer._wait_audio_close()
  asyncio.run(run())


def test_wrong_audio_view_does_not_stop_another_valid_listener():
  async def run():
    source = Source()
    source.mode = "low_power"
    viewer = source.make_viewer()
    view = viewer.start("driver", "paired")
    assert await viewer.audio(view, "paired") is None
    reader = viewer.audio_reader
    with pytest.raises(web.HTTPConflict):
      await viewer.audio("stale-token", "paired")
    assert viewer.view == view and viewer.audio_reader is reader and not reader.closed
    await viewer._release_audio_wait()
    assert reader.closed
  asyncio.run(run())


def test_cancel_during_direct_audio_open_closes_created_input():
  import threading
  async def run():
    source = Source()
    source.mode = "low_power"
    opened, release = threading.Event(), threading.Event()
    made = []
    def factory(mode):
      reader = FakeAudioReader(source, mode)
      made.append(reader)
      opened.set()
      release.wait(1)
      return reader
    viewer = server.Viewer(lambda: source, lambda: source, source.renew, source.clear,
                           lambda: source.now, factory, connection_allowed=lambda: source.parked)
    view = viewer.start("driver", "paired")
    pending = asyncio.create_task(viewer.audio(view, "paired"))
    assert await asyncio.wait_for(asyncio.to_thread(opened.wait), 1)
    pending.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
      await pending
    assert made and made[0].closed and viewer.audio_reader is None
  asyncio.run(run())


def test_audio_route_rechecks_pair_session_after_capture(tmp_path):
  async def run():
    source = Source()
    source.mode = "parked"
    source.audio_chunk = bytes(audio.MAX_CHUNK_BYTES)
    owner = config.OwnerStore(tmp_path / "audio-revoke")
    origin = "https://audio-revoke.unit.ts.net:8443"
    with owner.locked():
      key = owner.rotate({"transport": "serve", "origin": origin, "owner": "owner"})
    viewer = source.make_viewer()
    http = TestClient(TestServer(server.app_for(owner, viewer)))
    await http.start_server()
    headers = {"Tailscale-User-Login": "owner", "Origin": origin}
    try:
      paired = await http.post("/api/pair", json={"key": key}, headers=headers)
      headers["Cookie"] = f"{server.COOKIE}={paired.cookies[server.COOKIE].value}"
      response = await http.post("/api/view", headers=headers, json={"camera": "driver"})
      view = (await response.json())["view"]
      source.audio_on_read = lambda: owner.rotate(owner.read())
      revoked = await http.get("/api/audio", params={"view": view}, headers=headers)
      assert revoked.status == 401 and viewer.view is None
    finally:
      await http.close()
  asyncio.run(run())


def test_micd_reader_discards_pre_activation_and_stale_or_malformed_chunks():
  now = [1_000_000_000]
  messages = []
  class Audio:
    def __init__(self, data, rate=16000):
      self.data, self.sampleRate = data, rate
  class Message:
    valid = True
    def __init__(self, stamp, data, rate=16000):
      self.logMonoTime = stamp
      self.rawAudioData = Audio(data, rate)
  reader = audio.MicdAudioReader(lambda: object(), lambda _sock: messages.pop(0) if messages else None,
                                 clock_ns=lambda: now[0])
  reader.activate()
  messages.append(Message(now[0], bytes(800)))
  assert reader.read() is None  # Equal to activation boundary.
  now[0] += 1
  messages.append(Message(now[0], bytes(800)))
  assert reader.read() == bytes(800)
  messages.append(Message(now[0] - audio.MAX_AUDIO_AGE_NS, bytes(800)))
  assert reader.read() is None
  messages.append(Message(now[0], bytes(audio.MAX_CHUNK_BYTES + 2)))
  assert reader.read() is None
  messages.append(Message(now[0], bytes(800), rate=8000))
  assert reader.read() is None
  reader.close()


def test_sounddevice_capture_matches_micd_geometry_and_bounds_live_queue():
  import numpy as np
  from openpilot.system import micd
  calls = {}
  class InputStream:
    def __init__(self, **kwargs):
      calls.update(kwargs)
      self.started = self.stopped = self.closed = False
    def start(self):
      self.started = True
    def stop(self):
      self.stopped = True
    def close(self):
      self.closed = True
  now = [100]
  reader = audio.SoundDeviceAudioReader(InputStream, clock_ns=lambda: now[0])
  assert calls["channels"] == 1 and calls["samplerate"] == micd.SAMPLE_RATE == 16000
  assert calls["blocksize"] == micd.SAMPLE_BUFFER == 800 and "device" not in calls
  assert InputStream  # Stream is constructed with sounddevice's default device selection.
  callback = calls["callback"]
  for value in (.1, .2, .3):
    now[0] += 1
    callback(np.full((800, 1), value, dtype=np.float32), 800, None, None)
  chunk = reader.read()
  assert chunk is not None and len(chunk) == audio.MAX_CHUNK_BYTES
  assert reader.read() is None  # No retained sample ring.
  reader.activate(now[0])
  assert reader.read() is None
  reader.close()
  assert reader.stream.stopped and reader.stream.closed


def test_direct_stream_start_failure_closes_native_stream():
  class BrokenStream:
    def __init__(self, **_kwargs):
      self.closed = False
    def start(self):
      raise RuntimeError("device unavailable")
    def close(self):
      self.closed = True
  streams = []
  def factory(**kwargs):
    stream = BrokenStream(**kwargs)
    streams.append(stream)
    return stream
  with pytest.raises(RuntimeError):
    audio.SoundDeviceAudioReader(factory)
  assert streams[0].closed


def test_direct_tls_pairing(tmp_path):
  async def run():
    owner = config.OwnerStore(tmp_path / "state")
    with owner.locked():
      config.make_certificates(owner, ipaddress.ip_address("127.0.0.1"))
      key = owner.rotate({"transport": "direct", "origin": "https://127.0.0.1", "owner": ""})
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(owner.root / "server.pem")
    runner = web.AppRunner(server.app_for(owner, Source().make_viewer()))
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0, ssl_context=context)
    await site.start()
    port = runner.addresses[0][1]
    try:
      base = f"https://127.0.0.1:{port}"
      trust = ssl.create_default_context(cafile=str(owner.root / "phone-ca.crt"))
      async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as phone:
        with pytest.raises(aiohttp.ClientConnectorCertificateError):
          await phone.get(base)
        res = await phone.post(base + "/api/pair", json={"key": key}, ssl=trust, headers={"Origin": "https://127.0.0.1"})
        assert res.status == 200
        status = await phone.get(base + "/api/status", ssl=trust)
        assert status.status == 200 and (await status.json())["mode"] == "low_power"
    finally:
      await runner.cleanup()
  asyncio.run(run())


def test_hotspot_tls_enrollment_retry_login_and_rotation(tmp_path, monkeypatch):
  async def run():
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    from aiohttp import ClientSession, CookieJar

    owner = config.HotspotStore(tmp_path / "hotspot")
    owner.root.mkdir(mode=0o700)
    owner.initialize("a" * 32)
    pair = owner.read_pair()
    assert set(pair) == {"version", "vehicle", "ca", "key"}
    assert stat.S_IMODE(owner.file.stat().st_mode) == 0o600
    assert len(pair["key"]) == 43 and pair["vehicle"] == "a" * 32
    config.make_hotspot_certificate(owner, ipaddress.ip_address("127.0.0.1"))

    ca = x509.load_der_x509_certificate(base64.b64decode(pair["ca"]))
    ca_pem = ca.public_bytes(serialization.Encoding.PEM)
    ca_path = owner.root / "test-ca.pem"
    ca_path.write_bytes(ca_pem)
    config.make_hotspot_certificate(owner, ipaddress.ip_address("192.168.43.1"))
    moved_cert = x509.load_pem_x509_certificate((owner.root / "hotspot-server.pem").read_bytes().split(
      b"-----END PRIVATE KEY-----\n", 1)[1])
    assert moved_cert.issuer == ca.subject
    assert moved_cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value.get_values_for_type(
      x509.IPAddress) == [ipaddress.ip_address("192.168.43.1")]
    config.make_hotspot_certificate(owner, ipaddress.ip_address("127.0.0.1"))
    trust = ssl.create_default_context(cafile=str(ca_path))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(owner.root / "hotspot-server.pem")

    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    origin = f"https://127.0.0.1:{port}"
    source = Source()
    runner = web.AppRunner(server.app_for(owner, source.make_viewer(), "127.0.0.1", hotspot_port=port))
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", port, ssl_context=context)
    await site.start()
    refresh, wrong_refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    try:
      async with ClientSession(cookie_jar=CookieJar(unsafe=True)) as phone:
        base = origin
        status = await phone.get(base + "/api/status", ssl=trust)
        assert status.status == 401
        for path in ("/api/mobile/update", "/api/mobile/update.apk", "/api/mobile/trips"):
          assert (await phone.get(base + path, ssl=trust)).status == 401
        denied = await phone.post(base + "/api/mobile/enroll", json={"key": pair["key"], "refresh": refresh},
                                  headers={"Origin": "https://192.168.1.99:8443"}, ssl=trust)
        assert denied.status == 403
        bad = await phone.post(base + "/api/mobile/enroll", json={"key": secrets.token_urlsafe(32), "refresh": refresh},
                               headers={"Origin": origin}, ssl=trust)
        assert bad.status == 401
        enrolled = await phone.post(base + "/api/mobile/enroll", json={"key": pair["key"], "refresh": refresh},
                                    headers={"Origin": origin}, ssl=trust)
        assert enrolled.status == 200 and await enrolled.json() == {"paired": True}
        # A retry after a dropped response is idempotent only for the same pair credential.
        retry = await phone.post(base + "/api/mobile/enroll", json={"key": pair["key"], "refresh": refresh},
                                 headers={"Origin": origin}, ssl=trust)
        assert retry.status == 200
        changed = await phone.post(base + "/api/mobile/enroll", json={"key": pair["key"], "refresh": wrong_refresh},
                                   headers={"Origin": origin}, ssl=trust)
        assert changed.status == 401
        auth = owner.read_auth()
        assert auth["refresh"] == config.digest(refresh) and refresh not in owner.auth_file.read_text()
        logged_in = await phone.post(base + "/api/mobile/session", json={"refresh": refresh},
                                     headers={"Origin": origin}, ssl=trust)
        assert logged_in.status == 200
        assert logged_in.cookies[server.COOKIE]["secure"] and logged_in.cookies[server.COOKIE]["httponly"]
        assert (await phone.get(base + "/api/status", ssl=trust)).status == 200
        requested = []

        async def fake_trips(*args):
          requested.append(True)
          return {"trips": [{"id": "opaque", "path": [[37.0, 127.0]]}], "partial": False}

        monkeypatch.setattr(server, "_recent_trips", fake_trips, raising=False)
        trips = await phone.get(base + "/api/mobile/trips", ssl=trust)
        assert trips.status == 200 and trips.headers["Cache-Control"] == "no-store"
        assert (await trips.json())["trips"][0]["path"] == [[37.0, 127.0]]
        assert (await phone.get(base + "/api/mobile/trips?file=forbidden", ssl=trust)).status == 400
        assert (await phone.get(base + "/api/mobile/trips", ssl=trust)).status == 429
        assert requested == [True]
        release = await phone.get(base + "/api/mobile/update", ssl=trust)
        assert release.status == 200 and release.headers["Cache-Control"] == "no-store"
        metadata = await release.json()
        assert set(metadata) == {"versionCode", "versionName", "sha256", "size"}
        apk = await phone.get(base + "/api/mobile/update.apk", ssl=trust)
        assert apk.status == 200 and apk.content_type == "application/vnd.android.package-archive"
        content = await apk.read()
        assert len(content) == metadata["size"] and hashlib.sha256(content).hexdigest() == metadata["sha256"]
        assert (await phone.get(base + "/parkview.apk", ssl=trust)).status == 404
        source.parked = False
        for path in ("/api/mobile/update", "/api/mobile/update.apk", "/api/mobile/trips"):
          assert (await phone.get(base + path, ssl=trust)).status == 409
        source.parked = True
        owner.rotate_pairing()
        assert (await phone.get(base + "/api/mobile/trips", ssl=trust)).status == 401
        assert requested == [True]
        assert (await phone.get(base + "/api/mobile/update.apk", ssl=trust)).status == 401
        assert (await phone.get(base + "/api/status", ssl=trust)).status == 401
        stale = await phone.post(base + "/api/mobile/session", json={"refresh": refresh},
                                 headers={"Origin": origin}, ssl=trust)
        assert stale.status == 401
    finally:
      await runner.cleanup()

  asyncio.run(run())


def test_hotspot_discovery_is_narrow_and_nonce_bound():
  async def run():
    loop = asyncio.get_running_loop()
    parked = False
    protocol = server.HotspotDiscovery("b" * 32, ipaddress.ip_network("127.0.0.0/8"), parked=lambda: parked)
    transport, _ = await loop.create_datagram_endpoint(lambda: protocol, local_addr=("127.0.0.1", 0))
    received = loop.create_future()
    class Capture(asyncio.DatagramProtocol):
      def datagram_received(self, data, addr):
        if not received.done():
          received.set_result(data)
    capture, _ = await loop.create_datagram_endpoint(lambda: Capture(), local_addr=("127.0.0.1", 0))
    destination = ("127.0.0.1", transport.get_extra_info("sockname")[1])
    capture.sendto(f"PV5-PARK/1 {'b' * 32} {'c' * 32}".encode(), destination)
    await asyncio.sleep(0.03)
    assert not received.done()
    parked = True
    capture.sendto(f"PV5-PARK/1 {'d' * 32} {'c' * 32}".encode(), destination)
    await asyncio.sleep(0.03)
    assert not received.done()
    capture.sendto(f"PV5-PARK/1 {'b' * 32} {'c' * 32}".encode(), destination)
    assert await asyncio.wait_for(received, 1) == f"PV5-PARK/1 {'b' * 32} {'c' * 32} 8443".encode()
    transport.close()
    capture.close()

  asyncio.run(run())


def test_hotspot_claim_slot_is_atomic_and_expires(tmp_path, monkeypatch):
  import concurrent.futures
  import time
  owner = config.HotspotStore(tmp_path / "claim-slot")
  owner.initialize("f" * 32)
  pair = owner.read_pair()
  offer = server.hotspot_offer(owner, pair)
  assert offer.startswith(f"PV5-PARK/2 OFFER {'f' * 32} ".encode())
  fields = offer.decode().split(" ")
  assert len(fields) == 5 and base64.b64decode(fields[3], validate=True)
  key = pair["key"]
  claims = [secrets.token_urlsafe(32), secrets.token_urlsafe(32)]
  def claim(value):
    return owner.claim(pair["vehicle"], value)
  with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
    results = list(pool.map(claim, claims))
  assert sorted(results) == [False, True]
  winner = claims[results.index(True)]
  assert owner.claim(pair["vehicle"], winner)
  assert not owner.claim(pair["vehicle"], claims[results.index(False)])
  assert not owner.enroll(key, claims[results.index(False)])
  assert owner.read_auth()["refresh"] == config.digest(winner)
  assert server.hotspot_offer(owner, pair) is None

  expired = config.HotspotStore(tmp_path / "expired-claim")
  expired.initialize("1" * 32)
  expired_pair = expired.read_pair()
  auth = expired.read_auth()
  auth["pair_until"] = time.time() - 1
  expired.write_auth(auth)
  assert not expired.claim("1" * 32, secrets.token_urlsafe(32))
  assert server.hotspot_offer(expired, expired_pair) is None
  expired.auth_file.write_text("{bad json")
  assert not expired.claim("1" * 32, secrets.token_urlsafe(32))
  expired.auth_file.unlink()
  assert not expired.claim("1" * 32, secrets.token_urlsafe(32))


def test_hotspot_registration_arm_preserves_owner_and_slot(tmp_path):
  legacy = config.OwnerStore(tmp_path)
  with legacy.locked():
    legacy.rotate({"transport": "direct", "origin": "https://192.168.1.2", "owner": ""})
  before = legacy.file.read_bytes()
  with pytest.raises(ValueError):
    config.open_phone_registration(tmp_path)
  assert legacy.file.read_bytes() == before

  hotspot = config.HotspotStore(tmp_path / "hotspot-arm")
  fingerprint = config.open_phone_registration(hotspot.root)
  first = hotspot.read_pair()
  assert fingerprint == hotspot.fingerprint()
  assert config.open_phone_registration(hotspot.root) == fingerprint
  assert hotspot.read_pair() == first
  assert callable(hotspot.rotate_pairing) and callable(hotspot.claim) and callable(hotspot.enroll)
  refresh = secrets.token_urlsafe(32)
  assert hotspot.claim(first["vehicle"], refresh)
  auth_before = hotspot.auth_file.read_bytes()
  with pytest.raises(FileExistsError):
    config.open_phone_registration(hotspot.root)
  assert hotspot.auth_file.read_bytes() == auth_before
  assert len(fingerprint) == 14 and fingerprint == fingerprint.upper()

  orphan = config.HotspotStore(tmp_path / "orphan")
  orphan.root.mkdir(mode=0o700)
  orphan.auth_file.write_text('{"pair_until": 123}')
  with pytest.raises(PermissionError):
    config.open_phone_registration(orphan.root)


def test_hotspot_claim_real_tls_gateway_peer_and_parallel_requests(tmp_path, monkeypatch):
  async def run():
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    from aiohttp import ClientSession, CookieJar
    owner = config.HotspotStore(tmp_path / "claim-tls")
    owner.initialize("3" * 32)
    pair = owner.read_pair()
    ca = x509.load_der_x509_certificate(base64.b64decode(pair["ca"]))
    ca_path = owner.root / "test-ca.pem"
    ca_path.write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    trust = ssl.create_default_context(cafile=str(ca_path))
    config.make_hotspot_certificate(owner, ipaddress.ip_address("127.0.0.1"))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(owner.root / "hotspot-server.pem")
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    network = ipaddress.ip_network("127.0.0.0/8")
    monkeypatch.setattr(server, "interface_ipv4", lambda _if: (ipaddress.ip_address("127.0.0.1"), network))
    monkeypatch.setattr(server, "default_gateway", lambda *_args: ipaddress.ip_address("127.0.0.1"))
    runner = web.AppRunner(server.app_for(owner, Source().make_viewer(), "127.0.0.1", hotspot_port=port))
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", port, ssl_context=context).start()
    origin = f"https://127.0.0.1:{port}"
    refreshes = [secrets.token_urlsafe(32), secrets.token_urlsafe(32)]
    try:
      async with ClientSession(cookie_jar=CookieJar(unsafe=True)) as phone:
        async def send(value, extra=None):
          headers = {"Origin": origin, **(extra or {})}
          return await phone.post(origin + "/api/mobile/claim", json={"vehicle": pair["vehicle"], "refresh": value},
                                  headers=headers, ssl=trust)
        # Forwarded identity is ignored: only the actual socket peer and fresh
        # gateway route are considered. The positive route agrees with this peer.
        responses = await asyncio.gather(*(send(value, {"X-Forwarded-For": "198.51.100.3"}) for value in refreshes))
        codes = [response.status for response in responses]
        assert sorted(codes) == [200, 401]
        winner = refreshes[codes.index(200)]
        same = await send(winner)
        assert same.status == 200 and await same.json() == {"paired": True}
        wrong_schema = await phone.post(origin + "/api/mobile/claim", json={"vehicle": pair["vehicle"],
              "refresh": secrets.token_urlsafe(32), "key": pair["key"]}, headers={"Origin": origin}, ssl=trust)
        assert wrong_schema.status == 401
        monkeypatch.setattr(server, "default_gateway", lambda *_args: ipaddress.ip_address("127.0.0.2"))
        spoofed = await send(winner, {"X-Forwarded-For": "127.0.0.2"})
        assert spoofed.status == 403
    finally:
      await runner.cleanup()
  asyncio.run(run())


def test_hotspot_rebinds_tls_on_dhcp_change_and_clears_lease(tmp_path, monkeypatch):
  async def run():
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    from aiohttp import ClientConnectorError, ClientSession

    owner = config.HotspotStore(tmp_path / "hotspot-rebind")
    owner.initialize("e" * 32)
    pair = owner.read_pair()
    ca = x509.load_der_x509_certificate(base64.b64decode(pair["ca"]))
    ca_path = owner.root / "test-ca.pem"
    ca_path.write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    trust = ssl.create_default_context(cafile=str(ca_path))

    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    monkeypatch.setattr(config, "PUBLIC_PORT", port)
    addresses = {"current": ipaddress.ip_address("127.0.0.1")}
    network = ipaddress.ip_network("127.0.0.0/8")
    monkeypatch.setattr(server, "interface_ipv4", lambda _interface: (addresses["current"], network)
                        if addresses["current"] else None)
    monkeypatch.setattr(server, "default_gateway", lambda *_args: None)
    monkeypatch.setattr(server.camera, "clear_camera_lease", lambda: None)

    class FakeUdp:
      def sendto(self, *_args):
        pass
      def close(self):
        pass

    async def fake_udp(*_args):
      return FakeUdp()

    monkeypatch.setattr(server, "open_hotspot_udp", fake_udp)
    source = Source()
    viewer = source.make_viewer()
    task = asyncio.create_task(server.run_hotspot(owner, viewer, poll=0.02))

    async def wait_https(ip, success=True):
      url = f"https://{ip}:{port}/api/status"
      last = None
      async with ClientSession() as phone:
        for _ in range(100):
          try:
            response = await phone.get(url, ssl=trust, timeout=0.2)
            await response.read()
            if success and response.status == 401:
              return
            last = f"unexpected response {response.status}"
          except (ClientConnectorError, asyncio.TimeoutError, ssl.SSLError, OSError) as error:
            last = error
            if not success:
              return
          await asyncio.sleep(0.02)
      raise AssertionError(f"HTTPS did not become available for {ip}: {last}")

    try:
      await wait_https("127.0.0.1")
      cert1 = x509.load_pem_x509_certificate((owner.root / "hotspot-server.pem").read_bytes().split(
        b"-----END PRIVATE KEY-----\n", 1)[1])
      assert cert1.extensions.get_extension_for_class(x509.SubjectAlternativeName).value.get_values_for_type(
        x509.IPAddress) == [ipaddress.ip_address("127.0.0.1")]
      viewer.start("road", "test-session")
      addresses["current"] = ipaddress.ip_address("127.0.0.2")
      await wait_https("127.0.0.2")
      cert2 = x509.load_pem_x509_certificate((owner.root / "hotspot-server.pem").read_bytes().split(
        b"-----END PRIVATE KEY-----\n", 1)[1])
      assert cert2.issuer == ca.subject and cert2.serial_number != cert1.serial_number
      assert cert2.extensions.get_extension_for_class(x509.SubjectAlternativeName).value.get_values_for_type(
        x509.IPAddress) == [ipaddress.ip_address("127.0.0.2")]
      assert source.cleared == 1
      viewer.start("driver", "test-session")
      addresses["current"] = None
      for _ in range(100):
        if source.cleared >= 2:
          break
        await asyncio.sleep(0.02)
      assert source.cleared == 2
      await wait_https("127.0.0.2", success=False)
    finally:
      task.cancel()
      with pytest.raises(asyncio.CancelledError):
        await task

  asyncio.run(run())

def test_mobile_release_rejects_tampering_and_malformed_metadata(tmp_path, monkeypatch):
  monkeypatch.setattr(server, "MOBILE", tmp_path)
  path = tmp_path / "release.json"
  apk = tmp_path / "parkview.apk"
  apk.write_bytes(b"fixture")
  meta = {"versionCode": 6, "versionName": "1.5", "sha256": hashlib.sha256(b"fixture").hexdigest(), "size": 7}
  path.write_text(json.dumps(meta))
  assert server._mobile_release(True) == b"fixture"
  apk.write_bytes(b"changed")
  with pytest.raises(web.HTTPServiceUnavailable):
    server._mobile_release(True)
  for change in ({"size": 8}, {"size": True}, {"versionName": "/bad"}, {"versionCode": 0},
                 {"sha256": "x"*64}, {"source": "elsewhere"}):
    path.write_text(json.dumps({**meta, **change}))
    with pytest.raises(web.HTTPServiceUnavailable):
      server._mobile_release(False)


def test_trip_worker_is_reaped_on_park_loss(monkeypatch):
  class Job:
    returncode = None
    killed = False

    async def communicate(self):
      while not self.killed:
        await asyncio.sleep(0)
      return b"", None

    def kill(self):
      self.killed = True

  async def run():
    job = Job()

    async def spawn(*args, **kwargs):
      return job

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    viewer = server.Viewer(connection_allowed=lambda: False)
    with pytest.raises(web.HTTPConflict):
      await asyncio.wait_for(server._recent_trips(viewer), timeout=1)
    assert job.killed

  asyncio.run(run())
