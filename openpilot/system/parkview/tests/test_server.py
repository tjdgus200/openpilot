"""Exercise the HTTP boundary, session transitions and real TLS with local fixtures."""
import asyncio
import base64
import ipaddress
import secrets
import socket
import ssl
import stat

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
import pytest

from openpilot.system.parkview import config, server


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

  def snapshot(self, details=False):
    self.status_count += 1
    return {"parked": self.parked, "mode": "low_power" if self.parked else "unavailable", "groups": []}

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
    return server.Viewer(lambda: self, lambda: self, self.renew, self.clear, lambda: self.now)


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
        assert (await http.get("/api/frame", params={"view": token}, headers=headers)).status == 204
        assert (await http.post("/api/stop", json={"view": "old"}, headers=headers)).status == 204 and viewer.view == token
        assert (await http.post("/api/stop", json={"view": token}, headers=headers)).status == 204
        assert (await http.get("/api/frame", params={"view": token}, headers=headers)).status == 409
      source.parked = False
      assert (await http.post("/api/view", headers=headers, json={"camera": "driver"})).status == 409
      with owner.locked():
        owner.rotate(owner.read())
      assert (await http.get("/api/status", headers=headers)).status == 401
    finally:
      await http.close()
  asyncio.run(run())


def test_disconnect_expiry_and_shift_after_capture():
  source = Source()
  viewer = source.make_viewer()
  view = viewer.start("driver", "paired")
  source.now += 3
  with pytest.raises(web.HTTPConflict):
    viewer.frame(view, "paired")
  assert not source.reads and source.cleared == 1
  view = viewer.start("road", "paired")
  source.move_in_capture = True
  with pytest.raises(web.HTTPConflict):
    viewer.frame(view, "paired")
  assert source.reads == ["road"] and source.cleared == 2 and viewer.view is None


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


def test_hotspot_tls_enrollment_retry_login_and_rotation(tmp_path):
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
    runner = web.AppRunner(server.app_for(owner, Source().make_viewer(), "127.0.0.1", hotspot_port=port))
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", port, ssl_context=context)
    await site.start()
    refresh, wrong_refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    try:
      async with ClientSession(cookie_jar=CookieJar(unsafe=True)) as phone:
        base = origin
        status = await phone.get(base + "/api/status", ssl=trust)
        assert status.status == 401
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
        owner.rotate_pairing()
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
    protocol = server.HotspotDiscovery("b" * 32, ipaddress.ip_network("127.0.0.0/8"))
    transport, _ = await loop.create_datagram_endpoint(lambda: protocol, local_addr=("127.0.0.1", 0))
    received = loop.create_future()
    class Capture(asyncio.DatagramProtocol):
      def datagram_received(self, data, addr):
        if not received.done():
          received.set_result(data)
    capture, _ = await loop.create_datagram_endpoint(lambda: Capture(), local_addr=("127.0.0.1", 0))
    destination = ("127.0.0.1", transport.get_extra_info("sockname")[1])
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
