import asyncio
import ipaddress
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from aiohttp.test_utils import TestClient, TestServer
from aiohttp import web

from openpilot.selfdrive.carrot.server.features import parkview_registration as routes
from openpilot.selfdrive.carrot.server.features import settings as settings_feature
from openpilot.system.parkview import config


class ParkStatus:
  parked = True
  mode = "parked"

  def __init__(self):
    self.closed = False

  def snapshot(self):
    return {"parked": self.parked, "mode": self.mode}

  def close(self):
    self.closed = True


def _application():
  app = web.Application()
  routes.register(app)
  return app


def _network(monkeypatch, gateway="127.0.0.1"):
  network = ipaddress.ip_network("127.0.0.0/8")
  monkeypatch.setattr(routes.parkview_server, "interface_ipv4",
                      lambda _interface: (ipaddress.ip_address("127.0.0.1"), network))
  monkeypatch.setattr(routes.parkview_server, "default_gateway", lambda *_args: ipaddress.ip_address(gateway))


def test_portal_confirms_cabin_code_before_app_can_claim(tmp_path, monkeypatch):
  monkeypatch.setattr(config, "ROOT", tmp_path / "viewer")
  monkeypatch.setattr(routes.web_registration, "RUNTIME", tmp_path / "runtime")
  monkeypatch.setattr(routes.parkview_status, "StatusReader", ParkStatus)
  monkeypatch.setattr(routes.vehicle_settings, "current_is_pv5_on_c3", lambda: True)
  _network(monkeypatch)

  async def run():
    async with TestClient(TestServer(_application())) as client:
      headers = {"Origin": str(client.make_url("/").origin())}
      path = "/api/parkview/registration/"
      start = await client.post(path + "start", json={}, headers=headers)
      assert start.status == 200
      rid = (await start.json())["requestId"]
      assert not config.ROOT.exists()
      # The Carrot Web route never supplies the cabin code. Read it through
      # the same local-only function used by the physical screen.
      code = routes.web_registration.display_code()
      assert code
      wrong = "111111" if code == "000000" else "000000"
      response = await client.post(path + "confirm", json={"requestId": rid, "code": wrong}, headers=headers)
      assert response.status == 403 and not config.ROOT.exists()
      response = await client.post(path + "confirm", json={"requestId": rid, "code": code}, headers=headers)
      phone_store = config.HotspotStore(config.ROOT)
      assert response.status == 200 and (await response.json())["fingerprint"] == phone_store.fingerprint()
      assert routes.web_registration.display_code() is None
      vehicle = phone_store.read_pair()["vehicle"]
      assert phone_store.claim(vehicle, "a" * 43)
      assert not phone_store.claim(vehicle, "b" * 43)
      assert (await client.post(path + "start", json={}, headers=headers)).status == 409

  asyncio.run(run())


def test_registration_endpoints_require_live_gateway_same_origin_and_park(monkeypatch):
  async def run():
    _network(monkeypatch)
    status_reads = []

    class FreshPark(ParkStatus):
      def __init__(self):
        super().__init__()
        status_reads.append(self)

    monkeypatch.setattr(routes.parkview_status, "StatusReader", FreshPark)
    monkeypatch.setattr(routes.vehicle_settings, "current_is_pv5_on_c3", lambda: True)
    challenge_calls = []
    monkeypatch.setattr(routes.web_registration, "start_challenge",
                        lambda binding: challenge_calls.append(binding) or "a" * 32)
    monkeypatch.setattr(routes.web_registration, "confirm_challenge",
                        lambda binding, request_id, code: (challenge_calls.append((binding, request_id, code)) or "ABCD-1234-5678"))

    client = TestClient(TestServer(_application()))
    await client.start_server()
    try:
      origin = str(client.make_url("/").origin())
      headers = {"Origin": origin}
      started = await client.post("/api/parkview/registration/start", json={}, headers=headers)
      assert started.status == 200
      body = await started.json()
      assert body == {"ok": True, "requestId": "a" * 32}
      assert "code" not in body and challenge_calls == ["127.0.0.1|127.0.0.1"]
      assert status_reads[-1].closed

      confirmed = await client.post("/api/parkview/registration/confirm",
                                    json={"requestId": "a" * 32, "code": "123456"}, headers=headers)
      assert confirmed.status == 200
      assert await confirmed.json() == {"ok": True, "fingerprint": "ABCD-1234-5678"}
      assert challenge_calls[-1] == ("127.0.0.1|127.0.0.1", "a" * 32, "123456")
      assert status_reads[-1].closed

      rejected_origin = await client.post("/api/parkview/registration/start", json={},
                                          headers={"Origin": "http://127.0.0.1:1"})
      assert rejected_origin.status == 403 and not (await rejected_origin.json())["ok"]
      assert len(challenge_calls) == 2

      _network(monkeypatch, gateway="127.0.0.2")
      rejected_peer = await client.post("/api/parkview/registration/start", json={}, headers=headers)
      assert rejected_peer.status == 403 and not (await rejected_peer.json())["ok"]
      assert len(challenge_calls) == 2

      _network(monkeypatch)
      class NotParked(ParkStatus):
        parked = False
        mode = "onroad"
      monkeypatch.setattr(routes.parkview_status, "StatusReader", NotParked)
      rejected_park = await client.post("/api/parkview/registration/start", json={}, headers=headers)
      assert rejected_park.status == 409 and not (await rejected_park.json())["ok"]
      assert len(challenge_calls) == 2

      # A gateway change during the Park warmup must be caught immediately
      # before challenge state is touched.
      _network(monkeypatch)
      gateways = iter(("127.0.0.1", "127.0.0.2"))
      monkeypatch.setattr(routes.parkview_server, "default_gateway",
                          lambda *_args: ipaddress.ip_address(next(gateways)))
      monkeypatch.setattr(routes.parkview_status, "StatusReader", FreshPark)
      changed_gateway = await client.post("/api/parkview/registration/start", json={}, headers=headers)
      assert changed_gateway.status == 403 and len(challenge_calls) == 2

      # Likewise reject an identity that changes while the fresh status read
      # is warming; neither challenge creation nor confirmation may proceed.
      _network(monkeypatch)
      identity = iter((True, True, False))
      monkeypatch.setattr(routes.vehicle_settings, "current_is_pv5_on_c3", lambda: next(identity))
      changed_identity = await client.post("/api/parkview/registration/start", json={}, headers=headers)
      assert changed_identity.status == 409 and len(challenge_calls) == 2
    finally:
      await client.close()
  asyncio.run(run())


def test_settings_snapshot_marks_non_pv5_phone_registration_unavailable(monkeypatch):
  monkeypatch.setattr(settings_feature, "get_settings_cached", lambda: ({}, {}, {}, []))
  monkeypatch.setattr(settings_feature, "_settings_catalog_payload", lambda *_args: {"items_by_group": {}})
  monkeypatch.setattr(settings_feature, "get_param_values", lambda *_args: {})
  monkeypatch.setattr(settings_feature, "observe_param_values", lambda *_args: None)
  monkeypatch.setattr(settings_feature, "get_ssh_key_status", lambda: {})
  monkeypatch.setattr(settings_feature, "read_setting_favorites", lambda: {"favorites": []})
  monkeypatch.setattr(settings_feature, "read_setting_profiles", lambda: {"profiles": []})
  monkeypatch.setattr(settings_feature, "read_popular_values_memory", lambda: [])
  monkeypatch.setattr(settings_feature, "read_setting_unit_index", lambda: {"units": {}})
  monkeypatch.setattr(settings_feature, "current_is_pv5_on_c3", lambda: False)

  snapshot = settings_feature._settings_snapshot_payload()

  assert snapshot["pv5ParkPhone"] is False


def test_c3_family_pv5_identity_includes_tizi_and_fails_closed(monkeypatch):
  from openpilot.selfdrive.carrot.server.services import settings as vehicle_settings

  monkeypatch.setattr(vehicle_settings, "_current_car_params_identity",
                      lambda _params=None: ("hyundai", "KIA_PV5", False, False))
  hardware_module = SimpleNamespace(HARDWARE=SimpleNamespace(get_device_type=lambda: "tizi"))
  monkeypatch.setitem(sys.modules, "openpilot.system.hardware", hardware_module)
  assert vehicle_settings.current_is_pv5_on_c3()

  hardware_module.HARDWARE.get_device_type = lambda: "mici"
  assert not vehicle_settings.current_is_pv5_on_c3()
  monkeypatch.setattr(vehicle_settings, "_current_car_params_identity", lambda _params=None: None)
  hardware_module.HARDWARE.get_device_type = lambda: "tici"
  assert not vehicle_settings.current_is_pv5_on_c3()


def test_registration_start_uses_real_interface_parser_and_creates_cabin_code(tmp_path, monkeypatch):
  fcntl = pytest.importorskip("fcntl")
  local = ipaddress.IPv4Address("192.168.43.18")
  gateway = ipaddress.IPv4Address("192.168.43.17")
  subnet = ipaddress.IPv4Network("192.168.43.16/28")
  calls = []

  def ioctl(_fd, request, ifreq):
    assert ifreq.startswith(b"wlan0\0")
    calls.append(request)
    value = {0x8915: local, 0x891B: subnet.netmask}[request]
    return bytes(20) + value.packed + bytes(232)

  monkeypatch.setattr(fcntl, "ioctl", ioctl)
  monkeypatch.setattr(routes.parkview_server, "default_gateway",
                      lambda _interface, network: gateway if network == subnet else None)
  monkeypatch.setattr(routes.parkview_status, "StatusReader", ParkStatus)
  monkeypatch.setattr(routes.vehicle_settings, "current_is_pv5_on_c3", lambda: True)
  monkeypatch.setattr(routes.web_registration, "RUNTIME", tmp_path / "runtime")
  monkeypatch.setattr(config, "ROOT", tmp_path / "viewer")

  # Send real HTTP over loopback. Only the accepted socket's addresses
  # stand in for the two devices on the hotspot.
  addresses = {"sockname": (str(local), 7000), "peername": (str(gateway), 52000)}
  wifi_transport = SimpleNamespace(get_extra_info=addresses.get)
  @web.middleware
  async def wifi_socket(request, handler):
    with patch.object(web.Request, "transport", property(lambda _: wifi_transport)):
      return await handler(request)

  async def run():
    app = web.Application(middlewares=[wifi_socket])
    routes.register(app)
    async with TestClient(TestServer(app)) as client:
      authority = f"{local}:7000"
      response = await client.post("/api/parkview/registration/start", json={},
                                   headers={"Host": authority, "Origin": f"http://{authority}"})
      assert response.status == 200
      assert calls == [0x8915, 0x891B] * 2
      payload = await response.json()
      assert payload["ok"] is True and len(payload["requestId"]) == 32
      assert len(routes.web_registration.display_code()) == 6

  asyncio.run(run())
