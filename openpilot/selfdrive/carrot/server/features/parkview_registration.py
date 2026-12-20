"""Owner-confirmed first registration for the PV5 park-view phone app."""
from __future__ import annotations

import asyncio
import ipaddress
import json
import threading
import time

from aiohttp import web

from openpilot.system.parkview import server as parkview_server
from openpilot.system.parkview import status as parkview_status
from openpilot.system.parkview import web_registration
from openpilot.selfdrive.carrot.server.services import settings as vehicle_settings


_ERRORS = {
  "bad_request": (400, "요청 형식이 올바르지 않습니다."),
  "network": (403, "차량에 연결된 휴대폰에서만 등록할 수 있습니다."),
  "origin": (403, "안전한 동일 출처 요청만 허용됩니다."),
  "not_parked": (409, "차량이 주차 상태인지 확인할 수 없습니다. P단에서 다시 시도하세요."),
  "already": (409, "이미 휴대폰 한 대가 등록되어 있습니다. 등록된 휴대폰에서 주차 뷰어 앱을 여세요."),
  "expired": (410, "등록 확인 시간이 만료되었습니다. 처음부터 다시 시작하세요."),
  "denied": (403, "등록 확인 코드가 올바르지 않거나 요청이 만료되었습니다."),
  "rate": (429, "등록 확인 시도가 너무 많습니다. 잠시 후 다시 시도하세요."),
  "conflict": (409, "현재 주차 뷰어 설정에서는 휴대폰 등록을 시작할 수 없습니다."),
  "unavailable": (503, "주차 뷰어 상태를 확인할 수 없습니다. 잠시 후 다시 시도하세요."),
}
_PARK_PROBE_LOCK = threading.Lock()
_MAX_BODY_BYTES = 512


def _error(name: str) -> web.Response:
  status, message = _ERRORS[name]
  response = web.json_response({"ok": False, "error": message}, status=status)
  response.headers["Cache-Control"] = "no-store"
  return response


def _origin_matches_socket(request: web.Request, local: ipaddress.IPv4Address, port: int) -> bool:
  """Compare Host and Origin against the accepted socket, never proxy headers."""
  hosts = request.headers.getall("Host", [])
  origins = request.headers.getall("Origin", [])
  if (len(hosts) != 1 or len(origins) != 1 or request.content_type != "application/json" or
      request.headers.get("Sec-Fetch-Site", "same-origin") == "cross-site"):
    return False
  authority = f"{local}:{port}"
  return hosts[0] == authority and origins[0] == f"{request.scheme}://{authority}"


def _socket_binding(request: web.Request) -> tuple[str, int] | None:
  transport = request.transport
  if transport is None:
    return None
  sockname = transport.get_extra_info("sockname")
  peername = transport.get_extra_info("peername")
  try:
    local = ipaddress.IPv4Address(sockname[0])
    peer = ipaddress.IPv4Address(peername[0])
    port = int(sockname[1])
  except (ValueError, TypeError, IndexError):
    return None
  if not 1 <= port <= 65535:
    return None

  # Sample interface and route for every request. Forwarded headers and the
  # listener's startup address are not trusted as proof of the current peer.
  try:
    live = parkview_server.interface_ipv4("wlan0")
    if live is None or local != live[0] or peer not in live[1]:
      return None
    gateway = parkview_server.default_gateway("wlan0", live[1])
  except (OSError, ValueError, TypeError):
    return None
  if gateway is None or peer != gateway:
    return None
  if not _origin_matches_socket(request, local, port):
    return "", -1
  return f"{local}|{peer}", port


def _fresh_parked() -> bool:
  """Read fresh Park admission on demand, then release every reader socket."""
  if not _PARK_PROBE_LOCK.acquire(blocking=False):
    raise BlockingIOError("Park status probe is already active")
  reader = None
  try:
    if not vehicle_settings.current_is_pv5_on_c3():
      return False
    reader = parkview_status.StatusReader()
    deadline = time.monotonic() + 2.0
    while True:
      snapshot = reader.snapshot()
      if snapshot.get("mode") != "unavailable":
        return (snapshot.get("parked") is True and vehicle_settings.current_is_pv5_on_c3())
      if time.monotonic() >= deadline:
        return False
      time.sleep(0.1)
  finally:
    try:
      if reader is not None:
        reader.close()
    finally:
      _PARK_PROBE_LOCK.release()


async def _payload(request: web.Request, expected: set[str]) -> dict | None:
  if request.content_length is not None and request.content_length > _MAX_BODY_BYTES:
    return None
  try:
    raw = bytearray()
    async for chunk in request.content.iter_chunked(_MAX_BODY_BYTES):
      if len(raw) + len(chunk) > _MAX_BODY_BYTES:
        return None
      raw.extend(chunk)
    body = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_keys)
  except (ValueError, UnicodeError, TypeError):
    return None
  return body if isinstance(body, dict) and set(body) == expected else None


def _unique_keys(pairs):
  result = {}
  for key, value in pairs:
    if key in result:
      raise ValueError("duplicate JSON key")
    result[key] = value
  return result


async def _admit(request: web.Request, fields: set[str]) -> tuple[str, dict] | web.Response:
  """Check the live hotspot peer and origin before consuming request content."""
  first = _socket_binding(request)
  if first is None:
    return _error("network")
  binding, port = first
  if binding == "":
    return _error("origin")
  body = await _payload(request, fields)
  if body is None:
    return _error("bad_request")
  try:
    if not await asyncio.to_thread(_fresh_parked):
      return _error("not_parked")
    # Route and owner vehicle can change during a 2s low-power warmup. Sample
    # the accepted socket path again immediately before challenge mutation.
    second = _socket_binding(request)
    if second is None:
      return _error("network")
    if second[0] == "":
      return _error("origin")
    if second != (binding, port):
      return _error("network")
    if not await asyncio.to_thread(vehicle_settings.current_is_pv5_on_c3):
      return _error("not_parked")
    return binding, body
  except Exception as exc:
    return _challenge_error(exc)


def _challenge_error(exc: Exception) -> web.Response:
  if isinstance(exc, FileExistsError):
    return _error("already")
  if isinstance(exc, TimeoutError):
    return _error("expired")
  if isinstance(exc, PermissionError):
    return _error("denied")
  if isinstance(exc, BlockingIOError):
    return _error("rate")
  if isinstance(exc, ValueError):
    return _error("conflict")
  return _error("unavailable")


async def registration_start(request: web.Request) -> web.Response:
  admitted = await _admit(request, set())
  if isinstance(admitted, web.Response):
    return admitted
  binding, _body = admitted
  try:
    request_id = await asyncio.to_thread(web_registration.start_challenge, binding)
    response = web.json_response({"ok": True, "requestId": request_id})
    response.headers["Cache-Control"] = "no-store"
    return response
  except Exception as exc:
    return _challenge_error(exc)


async def registration_confirm(request: web.Request) -> web.Response:
  admitted = await _admit(request, {"requestId", "code"})
  if isinstance(admitted, web.Response):
    return admitted
  binding, body = admitted
  try:
    fingerprint = await asyncio.to_thread(web_registration.confirm_challenge, binding,
                                          body["requestId"], body["code"])
    response = web.json_response({"ok": True, "fingerprint": fingerprint})
    response.headers["Cache-Control"] = "no-store"
    return response
  except Exception as exc:
    return _challenge_error(exc)


def register(app: web.Application) -> None:
  app.router.add_post("/api/parkview/registration/start", registration_start)
  app.router.add_post("/api/parkview/registration/confirm", registration_confirm)
