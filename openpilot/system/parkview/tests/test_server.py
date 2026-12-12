"""Exercise the HTTP boundary, session transitions and real TLS with local fixtures."""
import asyncio
import ipaddress
import secrets
import ssl

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
import pytest

from openpilot.system.parkview import config, server


class Source:
  def __init__(self):
    self.parked = True
    self.reads = []
    self.status_count = 0
    self.leases = 0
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

  def renew(self):
    self.leases += 1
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
      for cam in ("driver", "road"):
        response = await http.post("/api/view", headers=headers, json={"camera": cam})
        assert response.status == 200
        token = (await response.json())["view"]
        assert (await http.get("/api/frame?view=wrong", headers=headers)).status == 409
        frame = await http.get("/api/frame", params={"view": token}, headers=headers)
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
