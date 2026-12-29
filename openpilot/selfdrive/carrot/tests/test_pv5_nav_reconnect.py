import asyncio
import json
from types import SimpleNamespace

import pytest
from aiohttp import WSMsgType
from aiohttp.test_utils import TestClient, TestServer

from openpilot.selfdrive.carrot import carrot_navi as navi
from openpilot.selfdrive.carrot.carrot_navi import CarrotNaviReceiver, ControlOwner, create_app
from openpilot.selfdrive.carrot.tests.test_carrot_navi import requirements_query


def pv5_receiver():
  return CarrotNaviReceiver(pv5_recovery=True)


def test_adaptive_is_short_lived_scoped_and_render_only():
  state = ControlOwner()
  source = ("phone", "1")
  for now in [2, 5, 10]:
    assert not state.reduced(source, now)
    state.finished(source, now, 1., True)
  assert state.reduced(source, 11)
  assert not state.reduced(("other", "1"), 11)
  assert not state.reduced(source, 55)
  assert not state.reduced(source, 9)
  state.finished(source, 44, 30., True)
  assert not state.reduced(source, 45)
  r = pv5_receiver()
  a = r.negotiate(requirements_query(), "1")
  b = r.negotiate(requirements_query(), "1", low_rate=True)
  for x, y in zip(a["streams"], b["streams"], strict=True):
    if x["kind"] == "render":
      assert (y["params"]["fps"], y["params"]["h264_bitrate_kbps"]) == (5, 1500)
    else:
      assert x["params"] == y["params"]
  assert r.health()["map_hz"] == 10 and r.health()["session_map_hz"] == 5
  r.negotiate(requirements_query(), "1")
  assert r.health()["session_map_hz"] == 10


@pytest.mark.asyncio
async def test_delayed_item_cannot_change_new_stream_or_set_error():
  receiver = pv5_receiver()
  async with TestClient(TestServer(create_app(receiver))) as client:
    ws = await client.ws_connect("/api/navi/ws/v2/control/test")
    await ws.send_json(requirements_query())
    prev = await ws.receive_json()
    await ws.send_json(requirements_query())
    current = await ws.receive_json()
    for kind, name in (("json", "vehicle"), ("render", "map_main")):
      item = await client.ws_connect(f"/api/navi/ws/v2/{kind}/{prev['session_id']}/{name}")
      msg = await asyncio.wait_for(item.receive(), 2)
      assert msg.type == WSMsgType.TEXT
      error = json.loads(msg.data)
      assert error["type"] == "protocol_error" and error["message"] == "stale v2 session"
      msg = await asyncio.wait_for(item.receive(), 2)
      assert msg.type == WSMsgType.CLOSE and msg.data == 1008
      await item.close()
    health = await (await client.get("/health")).json()
    assert health["session_id"] == current["session_id"] and not health.get("error")
    assert health["stream_totals"]["obsolete_item"] == 2
    assert not health["item_connections"] and not ws.closed
    await ws.close()


@pytest.mark.asyncio
async def test_broken_transports_reduce_only_reconnection():
  async with TestClient(TestServer(create_app(pv5_receiver()))) as client:
    for i in range(4):
      ws = await client.ws_connect("/api/navi/ws/v2/control/test")
      await ws.send_json(requirements_query())
      reply = await ws.receive_json(timeout=2)
      render = next(x for x in reply['streams'] if x['kind'] == 'render')
      assert render['params']['fps'] == (10 if i < 3 else 5)
      if i == 3:
        await ws.close()
        break
      ws._response.connection.transport.abort()
      await ws.close()
      for _ in range(30):
        if not (await (await client.get('/health')).json())['control_connected']:
          break
        await asyncio.sleep(.01)


@pytest.mark.asyncio
async def test_empty_navigation_session_releases_control_without_reviving_old_data(monkeypatch):
  monkeypatch.setattr(navi, "FIRST_ITEM_TIMEOUT_S", .2, raising=False)
  receiver = pv5_receiver()
  async with TestClient(TestServer(create_app(receiver))) as client:
    path = "/api/navi/ws/v2/control/test"
    first = await client.ws_connect(path)
    await first.send_json(requirements_query())
    previous = await first.receive_json()
    await first.close()
    idle = await client.ws_connect(path)
    assert not receiver.cereal_snapshot()["connected"]
    empty = await client.ws_connect(path)
    await empty.send_json(requirements_query())
    assert (await empty.receive_json())["session_id"] != previous["session_id"]
    assert not receiver.dashboard_snapshot()["connected"]
    assert not (await (await client.get("/health")).json())["data_connected"]
    # Preserve the established routing contract for a negotiated empty session.
    assert receiver.cereal_snapshot()["connected"] and not receiver.cereal_snapshot()["items"]
    closed = await empty.receive(timeout=1)
    assert closed.type == WSMsgType.CLOSE and closed.data == 1012
    await empty.close()

    live = await client.ws_connect(path)
    await live.send_json(requirements_query())
    manifest = await live.receive_json()
    sid = manifest["session_id"]
    stream = next(item for item in manifest["streams"] if item["name"] == "vehicle")
    item = await client.ws_connect(f"/api/navi/ws/v2/json/{sid}/vehicle")
    await item.send_json(dict(type="item_update", protocol_version=2, session_id=sid,
                              manifest_revision=manifest["revision"], schema_version=1, kind="json", name="vehicle",
                              stream_handle=stream["stream_handle"], sequence=1, source_timestamp_ms=1234, sent_at_ms=1235,
                              present=True, value={"speed_kph": 42.}))
    await asyncio.sleep(.3)
    assert receiver.cereal_snapshot()["connected"]
    assert receiver.health()["session_received_count"] == 1
    assert receiver.dashboard_snapshot()["connected"]
    assert (await (await client.get("/health")).json())["data_connected"]
    await live.close()
    for _ in range(50):
      if not receiver.cereal_snapshot()["connected"]:
        break
      await asyncio.sleep(.01)
    assert not receiver.cereal_snapshot()["connected"]
    await item.close()
    await idle.close()


@pytest.mark.asyncio
async def test_control_pong_does_not_wait_for_obsolete_item_close(monkeypatch):
  entered, release = asyncio.Event(), asyncio.Event()
  original = navi._safe_close_websocket

  async def delayed_close(ws, code, message):
    if message == b"session replaced":
      entered.set()
      await release.wait()
    await original(ws, code, message)

  monkeypatch.setattr(navi, '_safe_close_websocket', delayed_close)
  async with TestClient(TestServer(create_app(pv5_receiver()))) as client:
    control = await client.ws_connect('/api/navi/ws/v2/control/test', autoping=False)
    await control.send_json(requirements_query())
    first = await control.receive_json()
    old = await client.ws_connect(f"/api/navi/ws/v2/json/{first['session_id']}/vehicle")
    await control.send_json(requirements_query())
    current = await control.receive_json()
    assert current['session_id'] != first['session_id']
    await asyncio.wait_for(entered.wait(), 1)
    try:
      await control.ping(b"new-session")
      pong = await control.receive(timeout=.3)
      assert pong.type == WSMsgType.PONG and pong.data == b"new-session"
      fresh = await client.ws_connect(f"/api/navi/ws/v2/json/{current['session_id']}/vehicle")
      counters = await (await client.get('/health')).json()
      assert counters['item_connections'] == 1
      assert counters['stream_totals']['retired'] == 1
      assert not fresh.closed
    finally:
      release.set()
    assert (await old.receive(timeout=1)).type in (WSMsgType.CLOSE, WSMsgType.CLOSED)
    assert not fresh.closed

@pytest.mark.parametrize("model,not_car,expected", [("KIA_PV5", False, True), ("KIA_PV5", True, False), ("KIA_EV6", False, False)])
def test_reconnect_scope(model, not_car, expected):
  from openpilot.cereal import car

  raw = car.CarParams.new_message(brand="hyundai", carFingerprint=model, notCar=not_car).to_bytes()
  assert navi._pv5_receiver_enabled(SimpleNamespace(get={"CarParamsPersistent": raw}.get)) is expected
  for bad in (None, b"bad", b"0" * 32):
    assert not navi._pv5_receiver_enabled(SimpleNamespace(get=lambda key: bad))
  assert not navi._pv5_receiver_enabled(None)


@pytest.mark.asyncio
async def test_ordinary_receiver_keeps_negotiated_status_and_rate(monkeypatch):
  monkeypatch.setattr(navi, "FIRST_ITEM_TIMEOUT_S", .03, raising=False)
  receiver = CarrotNaviReceiver()
  async with TestClient(TestServer(create_app(receiver))) as client:
    ws = await client.ws_connect("/api/navi/ws/v2/control/test", autoping=False)
    await ws.send_json(requirements_query())
    reply = await ws.receive_json()
    assert next(x for x in reply["streams"] if x["kind"] == "render")["params"]["fps"] == 10
    await asyncio.sleep(.06)
    await ws.ping(b"ordinary")
    assert (await ws.receive(timeout=1)).type == WSMsgType.PONG
    assert receiver.dashboard_snapshot()["connected"] and receiver.cereal_snapshot()["connected"]
    assert "data_connected" not in await (await client.get("/health")).json()
    await ws.close()


@pytest.mark.asyncio
async def test_empty_session_is_released_without_transferring_ownership(monkeypatch):
  monkeypatch.setattr(navi, "FIRST_ITEM_TIMEOUT_S", .15, raising=False)
  receiver = pv5_receiver()
  path = "/api/navi/ws/v2/control/test"
  async with TestClient(TestServer(create_app(receiver))) as client:
    first = await client.ws_connect(path)
    await first.send_json(requirements_query())
    sid = (await first.receive_json())["session_id"]
    second = await client.ws_connect(path)
    await second.send_json(requirements_query())
    assert (await second.receive_json())["code"] == "receiver_busy"
    assert (await second.receive()).data == 1013
    assert receiver.health()["session_id"] == sid
    assert receiver.health()["control_connections"] == 1
    assert (await first.receive(timeout=1)).data == 1012
    await first.close()
    await second.close()
    fresh = await client.ws_connect(path)
    await fresh.send_json(requirements_query())
    assert (await fresh.receive_json())["session_id"] != sid
    assert receiver.cereal_snapshot()["items"] == {}
    await fresh.close()
