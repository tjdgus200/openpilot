"""Serve the paired phone app and one bounded, read-only camera view."""
import asyncio
import contextlib
import errno
from pathlib import Path
import secrets
import socket
import ssl
import time

from aiohttp import web

from openpilot.system.parkview import camera, config
from openpilot.system.parkview.status import StatusReader

STATIC = Path(__file__).with_name("static")
COOKIE = "__Host-pv5park"
ASSETS = {"": ("index.html", "text/html"), "app.js": ("app.js", "text/javascript"),
          "app.css": ("app.css", "text/css"), "icon.svg": ("icon.svg", "image/svg+xml"),
          "manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json")}
SECURITY = {
  "Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff",
  "Cross-Origin-Resource-Policy": "same-origin", "X-Frame-Options": "DENY",
  "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
  "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' blob:; "
                             "connect-src 'self'; manifest-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
}


class Viewer:
  def __init__(self, status_factory=StatusReader, camera_factory=camera.CameraReader, renew=camera.renew_camera_lease,
               clear=camera.clear_camera_lease, clock=time.monotonic):
    self.status_factory, self.camera_factory = status_factory, camera_factory
    self.renew, self.clear, self.clock = renew, clear, clock
    self.status = self.reader = None
    self.view = self.lens = self.owner = None
    self.expires = self.last_status = self.next_frame = 0.
    self.detail_deadline = 0.
    self.detail_owner = None
    self.timer = None

  def snapshot(self, details=False):
    if self.status is None:
      self.status = self.status_factory()
    self.last_status = self.clock()
    return self.status.snapshot(details=True) if details else self.status.snapshot()

  def stop(self):
    if self.view:
      self.clear()
    if self.reader is not None:
      self.reader.close()
    self.reader = self.view = self.lens = self.owner = None
    self.expires = self.next_frame = 0.

  def close(self):
    self.stop()
    if self.status is not None:
      self.status.close()
    self.status = None

  def start(self, lens, owner):
    self.stop()
    if not self.snapshot()["parked"]:
      raise web.HTTPConflict()
    if not self.renew():
      raise web.HTTPServiceUnavailable()
    self.view = secrets.token_urlsafe(24)
    self.owner, self.lens = owner, lens
    self.expires = self.clock() + camera.LEASE_SECONDS
    self.reader = self.camera_factory()
    return self.view

  def admit(self):
    if self.view and (self.clock() >= self.expires or not self.snapshot()["parked"]):
      self.stop()
    return self.view is not None

  def frame(self, view, owner):
    if not self.view or view != self.view or owner != self.owner or not self.admit():
      raise web.HTTPConflict()
    if self.clock() < self.next_frame:
      return None
    self.next_frame = self.clock() + 0.30
    if not self.renew():
      self.stop()
      raise web.HTTPServiceUnavailable()
    self.expires = self.clock() + camera.LEASE_SECONDS
    frame = self.reader.read(self.lens)
    # Re-read admission after capture/encoding, before releasing bytes.
    if not self.admit():
      raise web.HTTPConflict()
    return frame

  async def supervise(self, store):
    try:
      while self.status is not None:
        await asyncio.sleep(0.08 if self.detail_owner else 0.35 if self.view else 0.8)
        if self.detail_owner:
          state = store.read()
          if (self.clock() >= self.detail_deadline or state.get("session") != self.detail_owner or
              state.get("session_until", 0) <= time.time() or not self.status.snapshot(details=True)["parked"]):
            self.detail_owner = None
            self.status.snapshot()
        if self.view:
          state = store.read()
          if state.get("session") != self.owner or state.get("session_until", 0) <= time.time():
            self.stop()
          else:
            self.admit()
        if not self.view and not self.detail_owner and self.clock() - self.last_status >= 20:
          # MSGQ reader slots are not reclaimed on close. Retain the one passive
          # reader for reuse, without polling sockets while the app is idle.
          return
    except Exception:
      self.detail_owner = None
      self.stop()
      raise

  def watch(self, store):
    if self.timer is None or self.timer.done():
      self.timer = asyncio.create_task(self.supervise(store))


def app_for(store, viewer):
  startup = store.read()
  binding = (startup.get("transport"), startup.get("origin"), startup.get("owner"))
  @web.middleware
  async def authorize(request, handler):
    state = store.read()
    if not state or (state.get("transport"), state.get("origin"), state.get("owner")) != binding:
      raise web.HTTPServiceUnavailable()
    # The Serve backend is bound to loopback. Serve strips inbound identity
    # headers and supplies its authenticated value. Direct mode terminates TLS here.
    origin = state["origin"]
    if state["transport"] == "serve":
      if request.headers.getall("Tailscale-User-Login", []) != [state["owner"]]:
        raise web.HTTPForbidden()
    elif not request.secure:
      raise web.HTTPForbidden()
    if request.headers.get("Sec-Fetch-Site") == "cross-site" and request.path.startswith("/api/"):
      raise web.HTTPForbidden()
    if request.method == "POST" and (request.headers.get("Origin") != origin or request.content_type != "application/json"):
      raise web.HTTPForbidden()
    if request.path.startswith("/api/") and request.path != "/api/pair":
      if (not config.matches(request.cookies.get(COOKIE), state.get("session", ""))
          or state.get("session_until", 0) <= time.time()):
        raise web.HTTPUnauthorized()
    request["state"] = state
    return await handler(request)

  app = web.Application(middlewares=[authorize], client_max_size=2048)
  async def secure_headers(request, response):
    response.headers.update(SECURITY)
  app.on_response_prepare.append(secure_headers)

  async def payload(req):
    try:
      obj = await req.json()
      if not isinstance(obj, dict):
        raise ValueError()
      return obj
    except (ValueError, UnicodeError):
      raise web.HTTPBadRequest() from None

  async def pair(req):
    state = req["state"]
    token = store.redeem((await payload(req)).get("key"), state["origin"], state["owner"])
    if not token:
      raise web.HTTPUnauthorized()
    viewer.stop()
    response = web.json_response({"paired": True})
    response.set_cookie(COOKIE, token, secure=True, httponly=True, samesite="Strict", path="/", max_age=config.SESSION_SECONDS)
    return response

  async def status(req):
    details = req.query.get("details") == "1"
    data = viewer.snapshot(details=details)
    viewer.detail_owner = req["state"]["session"] if details and data["parked"] else None
    viewer.detail_deadline = viewer.clock() + 3.5 if viewer.detail_owner else 0.
    if viewer.view and not data["parked"]:
      viewer.stop()
    viewer.watch(store)
    return web.json_response(data)

  async def start(req):
    lens = (await payload(req)).get("camera")
    if lens not in ("road", "driver"):
      raise web.HTTPBadRequest()
    viewer.detail_owner = None
    viewer.watch(store)
    return web.json_response({"view": viewer.start(lens, req["state"]["session"])})

  async def frame(req):
    data = viewer.frame(req.query.get("view"), req["state"]["session"])
    if data is None:
      return web.Response(status=204)
    return web.Response(body=data, content_type="image/jpeg")

  async def stop(req):
    view = (await payload(req)).get("view")
    if view and view == viewer.view and req["state"]["session"] == viewer.owner:
      viewer.stop()
    return web.Response(status=204)

  async def asset(req):
    name = req.match_info.get("name", "")
    if name not in ASSETS:
      raise web.HTTPNotFound()
    filename, kind = ASSETS[name]
    return web.Response(body=(STATIC / filename).read_bytes(), content_type=kind)

  async def cleanup(_app):
    if viewer.timer is not None:
      viewer.timer.cancel()
      with contextlib.suppress(asyncio.CancelledError):
        await viewer.timer
    viewer.close()

  app.on_cleanup.append(cleanup)
  app.add_routes([web.get("/", asset), web.get("/{name}", asset), web.post("/api/pair", pair),
                  web.get("/api/status", status), web.post("/api/view", start), web.get("/api/frame", frame),
                  web.post("/api/stop", stop)])
  return app


def main():
  store = config.OwnerStore()
  state = store.read()
  if not state:
    return
  tls = None
  bind, port = "127.0.0.1", config.PROXY_PORT
  if state["transport"] == "direct":
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    tls.load_cert_chain(store.root / "server.pem")
    bind, port = state["bind"], config.PUBLIC_PORT
  camera.clear_camera_lease()
  # A private Wi-Fi or VPN address may become available after manager starts.
  while True:
    try:
      listener = socket.create_server((bind, port))
      break
    except OSError as error:
      if error.errno not in (errno.EADDRNOTAVAIL, errno.EADDRINUSE):
        raise
      time.sleep(5)
      current = store.read()
      if any(current.get(key) != state.get(key) for key in ("transport", "origin", "bind", "owner")):
        return
  with listener:
    web.run_app(app_for(store, Viewer()), sock=listener, ssl_context=tls, access_log=None, print=None)


if __name__ == "__main__":
  main()
