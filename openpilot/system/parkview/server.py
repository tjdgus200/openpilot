"""Serve the paired phone app and one bounded, read-only camera view."""
import asyncio
import contextlib
import errno
import hashlib
import json
import ipaddress
import os
import re
from pathlib import Path
import secrets
import socket
import ssl
import struct
import sys
import time

from aiohttp import web

from openpilot.system.parkview import audio, camera, config
from openpilot.system.parkview.admission import park_view_connection_allowed
from openpilot.system.parkview.status import StatusReader

STATIC = Path(__file__).with_name("static")
MOBILE = Path(__file__).with_name("mobile")
MAX_UPDATE_BYTES = 2 * 1024 * 1024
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

# A low-power Park View lease must produce a fresh frame periodically. This is
# longer than the camera lease itself, but shorter than manager's parked
# camera crash retry cooldown, so a wedged publisher cannot be kept awake by
# repeated empty frame polls.
DEEP_PARK_NO_FRAME_SECONDS = 12.0
PARK_CHECK_SECONDS = 0.1


class Viewer:
  def __init__(self, status_factory=StatusReader, camera_factory=camera.CameraReader, renew=camera.renew_camera_lease,
               clear=camera.clear_camera_lease, clock=time.monotonic, audio_factory=audio.reader_for_mode,
               connection_allowed=None):
    self.status_factory, self.camera_factory = status_factory, camera_factory
    self.renew, self.clear, self.clock = renew, clear, clock
    self.audio_factory = audio_factory
    self.status = self.reader = None
    self.view = self.lens = self.owner = None
    self.frame_job = self.frame_reader = None
    self.expires = self.last_status = 0.
    self.next_lease_renew = 0.
    self.deep_park_frame_deadline = None
    self.audio_reader = self.micd_audio_reader = self.audio_mode = None
    self.audio_until = 0.
    self.audio_lock = asyncio.Lock()
    self.audio_close_task = None
    self.detail_deadline = 0.
    self.detail_owner = None
    self.timer = None
    self._connection_allowed = park_view_connection_allowed if connection_allowed is None else connection_allowed
    self.park_lost = None

  def snapshot(self, details=False, *, admission_only=False):
    if self.status is None:
      self.status = self.status_factory()
    self.last_status = self.clock()
    return self.status.snapshot(details=details, admission_only=admission_only)

  def connection_allowed(self):
    if self.park_lost is not None and self.park_lost.is_set():
      return False
    if self._connection_allowed():
      return True
    if self.park_lost is not None:
      self.park_lost.set()
    return False

  def require_parked(self):
    if not self.connection_allowed():
      self.detail_owner = None
      self.stop()
      raise web.HTTPConflict()

  def stop(self):
    if self.view:
      self.clear()
    self._release_audio()
    if self.reader is not None:
      reader = self.reader
      if self.frame_job is not None and self.frame_reader is reader:
        # Finish reading the mapped buffer before releasing the native client.
        def retire(job):
          if not job.cancelled():
            job.exception()
          reader.close()
          if self.frame_job is job:
            self.frame_job = self.frame_reader = None
        self.frame_job.add_done_callback(retire)
      else:
        reader.close()
    self.reader = self.view = self.lens = self.owner = None
    self.expires = 0.
    self.next_lease_renew = 0.
    self.deep_park_frame_deadline = None

  def close(self):
    self.stop()
    self.detail_owner = None
    self.detail_deadline = 0.
    if self.micd_audio_reader is not None:
      self.micd_audio_reader.close()
      self.micd_audio_reader = None
    if self.status is not None:
      self.status.close()
    self.status = None

  def _release_audio(self):
    reader, mode = self.audio_reader, self.audio_mode
    self.audio_reader = self.audio_mode = None
    self.audio_until = 0.
    # Retain at most one conflated micd subscription for reuse. A deep-Park
    # direct input stream is stopped whenever its viewer listener expires.
    if reader is not None and mode == "low_power":
      try:
        loop = asyncio.get_running_loop()
        self.audio_close_task = loop.create_task(asyncio.to_thread(reader.close))
      except RuntimeError:
        reader.close()

  async def _wait_audio_close(self):
    if self.audio_close_task is not None:
      task, self.audio_close_task = self.audio_close_task, None
      await task

  async def _release_audio_wait(self):
    self._release_audio()
    try:
      await self._wait_audio_close()
    except Exception:
      pass

  async def _open_audio(self, mode):
    task = asyncio.create_task(asyncio.to_thread(self.audio_factory, mode))
    try:
      return await asyncio.shield(task)
    except asyncio.CancelledError:
      try:
        reader = await task
      except Exception:
        pass
      else:
        try:
          await asyncio.to_thread(reader.close)
        except Exception:
          pass
      raise

  def start(self, lens, owner):
    self.stop()
    self.require_parked()
    state = self.snapshot()
    if not state["parked"]:
      raise web.HTTPConflict()
    if not self.renew(lens):
      raise web.HTTPServiceUnavailable()
    self.view = secrets.token_urlsafe(24)
    self.owner, self.lens = owner, lens
    self.expires = self.clock() + camera.LEASE_SECONDS
    self.next_lease_renew = self.clock() + camera.LEASE_SECONDS / 3
    if state.get("mode") == "low_power":
      self.deep_park_frame_deadline = self.clock() + DEEP_PARK_NO_FRAME_SECONDS
    self.reader = self.camera_factory()
    return self.view

  def admit(self):
    return self.admission_state() is not None

  def admission_state(self):
    if not self.view:
      return None
    if self.clock() >= self.expires:
      self.stop()
      return None
    if not self.connection_allowed():
      self.stop()
      return None
    state = self.snapshot(admission_only=True)
    if not state.get("parked"):
      self.stop()
      return None
    if state.get("mode") == "low_power" and self.deep_park_frame_deadline is None:
      # The same view may have started in ordinary Park and transitioned to
      # deep Park. Begin the bound on this first deep-state observation.
      self.deep_park_frame_deadline = self.clock() + DEEP_PARK_NO_FRAME_SECONDS
    if (self.deep_park_frame_deadline is not None
        and self.clock() >= self.deep_park_frame_deadline):
      self.stop()
      return None
    return state

  async def frame(self, view, owner):
    if not self.view or view != self.view or owner != self.owner or not self.admit():
      raise web.HTTPConflict()
    now = self.clock()
    if now >= self.next_lease_renew:
      if not self.renew(self.lens):
        self.stop()
        raise web.HTTPServiceUnavailable()
      self.next_lease_renew = now + camera.LEASE_SECONDS / 3
    self.expires = now + camera.LEASE_SECONDS
    # One capture at a time, including across lens changes. A slow first
    # import, buffer setup, or JPEG leaves the HTTP loop free to renew the
    # lease and process status, stop and session changes.
    reader = self.reader
    if self.frame_job is None:
      self.frame_reader = reader
      self.frame_job = asyncio.get_running_loop().run_in_executor(None, reader.read, self.lens)
    elif self.frame_reader is not reader:
      return None
    job = self.frame_job
    done, _ = await asyncio.wait((job,), timeout=0.1)
    if self.view != view or self.owner != owner or self.reader is not reader or not self.admit():
      raise web.HTTPConflict()
    if not done or self.frame_job is not job:
      return None
    self.frame_job = self.frame_reader = None
    frame = job.result()
    if frame is not None and not reader.frame_is_fresh(self.lens):
      return None
    if frame is not None and self.deep_park_frame_deadline is not None:
      # Only a successfully returned fresh frame buys another bounded window,
      # including across the normal-Park handoff. Polls, empty results and late
      # jobs cannot extend it.
      self.deep_park_frame_deadline = self.clock() + DEEP_PARK_NO_FRAME_SECONDS
    return frame

  async def audio(self, view, owner):
    """Return one live PCM chunk only during the current authenticated driver view."""
    async with self.audio_lock:
      if not self.view or view != self.view or owner != self.owner or self.lens != "driver":
        raise web.HTTPConflict()
      state = self.admission_state()
      if state is None:
        await self._release_audio_wait()
        raise web.HTTPConflict()
      mode = state.get("mode")
      if not state.get("parked") or mode not in ("parked", "low_power"):
        await self._release_audio_wait()
        raise web.HTTPConflict()

      if self.audio_mode is not None and self.audio_mode != mode:
        # Finish releasing deep-Park direct capture before normal micd resumes.
        await self._release_audio_wait()
      await self._wait_audio_close()
      reader = self.audio_reader
      try:
        if reader is None:
          if mode == "parked":
            if self.micd_audio_reader is None:
              self.micd_audio_reader = await self._open_audio(mode)
            reader = self.micd_audio_reader
          else:
            reader = await self._open_audio(mode)
          reader.activate()
          self.audio_reader, self.audio_mode = reader, mode
        self.audio_until = self.clock() + 0.5
        if mode == "parked":
          # Micd MSGQ reads are nonblocking; keep the 20 Hz request path light.
          chunk = reader.read()
        else:
          read_task = asyncio.create_task(asyncio.to_thread(reader.read))
          try:
            chunk = await asyncio.shield(read_task)
          except asyncio.CancelledError:
            try:
              await read_task
            except Exception:
              pass
            raise
      except asyncio.CancelledError:
        await self._release_audio_wait()
        raise
      except Exception:
        await self._release_audio_wait()
        raise web.HTTPServiceUnavailable() from None

      # Audio polling cannot extend or renew the existing camera lease.
      after = self.admission_state()
      if after is None:
        await self._release_audio_wait()
        raise web.HTTPConflict()
      if (not after.get("parked") or after.get("mode") != mode or self.view != view
          or self.owner != owner or self.lens != "driver"):
        await self._release_audio_wait()
        raise web.HTTPConflict()
      if chunk is None:
        return None
      if not isinstance(chunk, bytes) or not 0 < len(chunk) <= audio.MAX_CHUNK_BYTES or len(chunk) % 2:
        await self._release_audio_wait()
        raise web.HTTPServiceUnavailable()
      return chunk

  async def supervise(self, store):
    try:
      while self.status is not None:
        await asyncio.sleep(0.08 if self.detail_owner or self.audio_reader is not None else 0.35 if self.view else 0.8)
        if not self.connection_allowed():
          self.detail_owner = None
          self.stop()
          return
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
            current = self.snapshot()
            if (self.audio_reader is not None
                and (not current.get("parked") or current.get("mode") != self.audio_mode)):
              await self._release_audio_wait()
            self.admit()
        if self.audio_reader is not None and self.clock() >= self.audio_until:
          await self._release_audio_wait()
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


def _mobile_release(with_apk):
  """Read only the packaged Android release, never any request-supplied path."""
  try:
    with (MOBILE / "release.json").open("rb") as stream:
      raw = stream.read(1025)
    if len(raw) > 1024:
      raise ValueError
    release = json.loads(raw)
    if (not isinstance(release, dict) or set(release) != {"versionCode", "versionName", "size", "sha256"}
        or type(release["versionCode"]) is not int or not 0 < release["versionCode"] < 2**31
        or not isinstance(release["versionName"], str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,39}", release["versionName"])
        or type(release["size"]) is not int or not 0 < release["size"] <= MAX_UPDATE_BYTES
        or not isinstance(release["sha256"], str) or not re.fullmatch("[a-f0-9]{64}", release["sha256"])):
      raise ValueError
    path = MOBILE / "parkview.apk"
    if path.is_symlink() or not path.is_file() or path.stat().st_size != release["size"]:
      raise ValueError
    if not with_apk:
      return release
    with path.open("rb") as stream:
      body = stream.read(release["size"] + 1)
    if len(body) != release["size"] or hashlib.sha256(body).hexdigest() != release["sha256"]:
      raise ValueError
    return body
  except (OSError, ValueError, RecursionError):
    raise web.HTTPServiceUnavailable() from None


async def _recent_trips(viewer):
  """Keep decompression, parsing and disk IO off the status/video event loop."""
  env = dict(os.environ, OMP_NUM_THREADS="1", OPENBLAS_NUM_THREADS="1")
  try:
    process = await asyncio.create_subprocess_exec(
      sys.executable, "-B", "-m", "openpilot.system.parkview.trip_worker", str(os.getpid()),
      stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, env=env)
  except OSError:
    raise web.HTTPServiceUnavailable() from None
  job = asyncio.create_task(process.communicate())
  try:
    deadline = time.monotonic() + 9.
    while not job.done():
      viewer.require_parked()
      if time.monotonic() >= deadline or viewer.view is not None:
        raise web.HTTPServiceUnavailable()
      await asyncio.wait((job,), timeout=PARK_CHECK_SECONDS)
    data, _ = job.result()
    if process.returncode or len(data) > 128 * 1024:
      raise web.HTTPServiceUnavailable()
    result = json.loads(data)
    if not isinstance(result, dict) or not isinstance(result.get("trips"), list):
      raise web.HTTPServiceUnavailable()
    return result
  except (OSError, ValueError):
    raise web.HTTPServiceUnavailable() from None
  finally:
    if process.returncode is None:
      with contextlib.suppress(ProcessLookupError):
        process.kill()
    await asyncio.gather(job, return_exceptions=True)


def app_for(store, viewer, hotspot_address=None, close_viewer=True, hotspot_port=config.PUBLIC_PORT):
  hotspot = isinstance(store, config.HotspotStore)
  def current_state():
    if hotspot:
      state = store.read()
      if not state or hotspot_address is None:
        return {}
      state["origin"] = f"https://{hotspot_address}:{hotspot_port}"
      return state
    return store.read()
  startup = current_state()
  binding = (startup.get("transport"), startup.get("origin"), startup.get("owner"), startup.get("vehicle"))
  @web.middleware
  async def authorize(request, handler):
    state = current_state()
    if not state or (state.get("transport"), state.get("origin"), state.get("owner"), state.get("vehicle")) != binding:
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
    mobile_open = hotspot and request.path in ("/api/mobile/enroll", "/api/mobile/session", "/api/mobile/claim")
    if request.path.startswith("/api/") and request.path != "/api/pair" and not mobile_open:
      if (not config.matches(request.cookies.get(COOKIE), state.get("session", ""))
          or state.get("session_until", 0) <= time.time()):
        raise web.HTTPUnauthorized()
    if hotspot and request.path == "/api/pair":
      raise web.HTTPNotFound()
    # Media handlers recheck Park before and after obtaining each sample.
    if request.path not in ("/api/frame", "/api/audio"):
      viewer.require_parked()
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
    except (ValueError, UnicodeError):
      raise web.HTTPBadRequest() from None
    viewer.require_parked()
    return obj

  async def pair(req):
    state = req["state"]
    token = store.redeem((await payload(req)).get("key"), state["origin"], state["owner"])
    if not token:
      raise web.HTTPUnauthorized()
    viewer.stop()
    response = web.json_response({"paired": True})
    response.set_cookie(COOKIE, token, secure=True, httponly=True, samesite="Strict", path="/", max_age=config.SESSION_SECONDS)
    return response

  async def mobile_enroll(req):
    if not hotspot:
      raise web.HTTPNotFound()
    data = await payload(req)
    if set(data) != {"key", "refresh"} or not store.enroll(data.get("key"), data.get("refresh")):
      raise web.HTTPUnauthorized()
    return web.json_response({"paired": True})

  async def mobile_claim(req):
    if not hotspot:
      raise web.HTTPNotFound()
    data = await payload(req)
    # The address and gateway are sampled now, never inherited from listener
    # startup or forwarded headers. Only the actual current wlan0 gateway peer
    # may make the initial claim.
    peer = req.transport.get_extra_info("peername") if req.transport else None
    try:
      peer_ip = ipaddress.IPv4Address(peer[0])
    except (ValueError, TypeError, IndexError):
      raise web.HTTPForbidden() from None
    live = interface_ipv4("wlan0")
    if live is None or hotspot_address is None or live[0] != ipaddress.IPv4Address(hotspot_address):
      raise web.HTTPForbidden()
    gateway = default_gateway("wlan0", live[1])
    if gateway is None or peer_ip != gateway or peer_ip not in live[1]:
      raise web.HTTPForbidden()
    if set(data) != {"vehicle", "refresh"} or not store.claim(data.get("vehicle"), data.get("refresh")):
      raise web.HTTPUnauthorized()
    return web.json_response({"paired": True})

  async def mobile_session(req):
    if not hotspot:
      raise web.HTTPNotFound()
    data = await payload(req)
    if set(data) != {"refresh"}:
      raise web.HTTPUnauthorized()
    token = store.issue_session(data.get("refresh"))
    if not token:
      raise web.HTTPUnauthorized()
    response = web.json_response({"paired": True})
    response.set_cookie(COOKIE, token, secure=True, httponly=True, samesite="Strict", path="/", max_age=config.SESSION_SECONDS)
    return response

  async def status(req):
    details = req.query.get("details") == "1"
    data = viewer.snapshot(details=details)
    if not data["parked"]:
      viewer.detail_owner = None
      viewer.stop()
      raise web.HTTPConflict()
    if details:
      viewer.require_parked()
    viewer.detail_owner = req["state"]["session"] if details else None
    viewer.detail_deadline = viewer.clock() + 3.5 if viewer.detail_owner else 0.
    viewer.watch(store)
    return web.json_response(data)

  async def start(req):
    lens = (await payload(req)).get("camera")
    if lens not in ("road", "wide", "driver"):
      raise web.HTTPBadRequest()
    viewer.detail_owner = None
    viewer.watch(store)
    return web.json_response({"view": viewer.start(lens, req["state"]["session"])})

  async def frame(req):
    data = await viewer.frame(req.query.get("view"), req["state"]["session"])
    require_current_media_session(req)
    if data is None:
      return web.Response(status=204)
    return web.Response(body=data, content_type="image/jpeg")

  def require_current_media_session(req):
    live = current_state()
    if not live or (live.get("transport"), live.get("origin"), live.get("owner"), live.get("vehicle")) != binding:
      viewer.stop()
      raise web.HTTPServiceUnavailable()
    if live.get("session") != req["state"]["session"] or live.get("session_until", 0) <= time.time():
      viewer.stop()
      raise web.HTTPUnauthorized()

  reading_trips = False
  next_trip_read = 0.

  async def mobile_trips(req):
    nonlocal reading_trips, next_trip_read
    if not hotspot:
      raise web.HTTPNotFound()
    if req.query_string:
      raise web.HTTPBadRequest()
    if viewer.view is not None:
      raise web.HTTPConflict()
    if reading_trips or time.monotonic() < next_trip_read:
      raise web.HTTPTooManyRequests()
    reading_trips = True
    try:
      data = await _recent_trips(viewer)
      viewer.require_parked()
      require_current_media_session(req)
      return web.json_response(data)
    finally:
      reading_trips = False
      next_trip_read = time.monotonic() + 3.

  async def mobile_update(req):
    if not hotspot:
      raise web.HTTPNotFound()
    with_apk = req.path == "/api/mobile/update.apk"
    data = await asyncio.to_thread(_mobile_release, with_apk)
    viewer.require_parked()
    require_current_media_session(req)
    if not with_apk:
      return web.json_response(data)
    return web.Response(body=data, content_type="application/vnd.android.package-archive")

  async def audio_chunk(req):
    data = await viewer.audio(req.query.get("view"), req["state"]["session"])
    require_current_media_session(req)
    if data is None:
      return web.Response(status=204)
    return web.Response(body=data, content_type="application/octet-stream",
                        headers={"X-Audio-Sample-Rate": str(audio.SAMPLE_RATE),
                                 "X-Audio-Channels": "1", "X-Audio-Format": "pcm_s16le"})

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
    if close_viewer:
      await viewer._release_audio_wait()
      viewer.close()

  app.on_cleanup.append(cleanup)
  app.add_routes([web.get("/", asset), web.get("/{name}", asset), web.post("/api/pair", pair),
                  web.post("/api/mobile/enroll", mobile_enroll), web.post("/api/mobile/claim", mobile_claim),
                  web.post("/api/mobile/session", mobile_session),
                  web.get("/api/mobile/trips", mobile_trips, allow_head=False),
                  web.get("/api/mobile/update", mobile_update), web.get("/api/mobile/update.apk", mobile_update),
                  web.get("/api/status", status), web.post("/api/view", start), web.get("/api/frame", frame),
                  web.get("/api/audio", audio_chunk),
                  web.post("/api/stop", stop)])
  return app


def interface_ipv4(interface="wlan0"):
  """Return the current IPv4 address and its on-link subnet without shelling out."""
  try:
    import fcntl
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
      name = interface.encode("ascii")[:15]
      addr_req = fcntl.ioctl(probe.fileno(), 0x8915, struct.pack("256s", name))
      mask_req = fcntl.ioctl(probe.fileno(), 0x891B, struct.pack("256s", name))
      address = ipaddress.IPv4Address(addr_req[20:24])
      mask = ipaddress.IPv4Address(mask_req[20:24])
      network = ipaddress.IPv4Network((address, str(mask)), strict=False)
      if address.is_unspecified or address.is_loopback or address.is_link_local or not any(address in n for n in config.PRIVATE_NETS):
        return None
      return address, network
    finally:
      probe.close()
  except (OSError, ValueError, ImportError):
    return None


def default_gateway(interface="wlan0", network=None):
  """Read the IPv4 default route for the selected Wi-Fi interface."""
  try:
    for line in Path("/proc/net/route").read_text().splitlines()[1:]:
      fields = line.split()
      if len(fields) < 4 or fields[0] != interface or fields[1] != "00000000":
        continue
      raw = bytes.fromhex(fields[2])
      gateway = ipaddress.IPv4Address(struct.unpack("<I", raw)[0])
      if network is not None and gateway in network and not gateway.is_unspecified:
        return gateway
  except (OSError, ValueError, IndexError, struct.error):
    pass
  return None


class HotspotDiscovery(asyncio.DatagramProtocol):
  REQUEST = re.compile(rb"PV5-PARK/1 ([0-9a-f]{32}) ([0-9a-f]{32})\Z")

  def __init__(self, vehicle, network, clock=time.monotonic, parked=None):
    self.vehicle, self.network, self.clock = vehicle, network, clock
    self.parked = park_view_connection_allowed if parked is None else parked
    self.transport = None
    self.last_reply = {}

  def connection_made(self, transport):
    self.transport = transport

  def datagram_received(self, data, addr):
    if len(data) > 96:
      return
    match = self.REQUEST.fullmatch(data)
    if not match or match.group(1).decode("ascii") != self.vehicle:
      return
    try:
      source = ipaddress.IPv4Address(addr[0])
    except (ValueError, IndexError):
      return
    if source not in self.network:
      return
    now = self.clock()
    if now - self.last_reply.get(str(source), -1e9) < 0.25:
      return
    if not self.parked():
      return
    if len(self.last_reply) >= 64 and str(source) not in self.last_reply:
      # Bound attacker-controlled per-source state.
      oldest = min(self.last_reply, key=self.last_reply.get)
      self.last_reply.pop(oldest, None)
    self.last_reply[str(source)] = now
    reply = b"PV5-PARK/1 " + match.group(1) + b" " + match.group(2) + b" 8443"
    self.transport.sendto(reply, addr)


async def open_hotspot_udp(loop, address, interface, protocol):
  """Bind challenge discovery to wlan0; use unicast-only fallback if device pinning is denied."""
  sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
  try:
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    bind_addr = str(address)
    try:
      sock.setsockopt(socket.SOL_SOCKET, getattr(socket, "SO_BINDTODEVICE", 25), interface.encode("ascii") + b"\0")
      bind_addr = "0.0.0.0"
    except OSError:
      # Unprivileged kernels still get same-subnet unicast challenges without
      # exposing a wildcard listener on Ethernet or cellular-facing interfaces.
      pass
    sock.bind((bind_addr, 38448))
    transport, _ = await loop.create_datagram_endpoint(lambda: protocol, sock=sock)
    return transport
  except BaseException:
    sock.close()
    raise


def hotspot_offer(store, pair):
  """Return the public-CA enrollment offer only while local registration is armed."""
  auth = store.read_auth()
  if not store.auth_valid() or auth.get("refresh") or time.time() >= auth.get("pair_until", 0):
    return None
  return f"PV5-PARK/2 OFFER {pair['vehicle']} {pair['ca']} 8443".encode("ascii")


async def run_hotspot(store=None, viewer=None, interface="wlan0", poll=1.0):
  store = store or config.HotspotStore()
  if not store.read_pair():
    return
  viewer = viewer or Viewer()
  await _run_parked(viewer, lambda: _serve_hotspot(store, viewer, interface, poll))


async def _run_parked(viewer, serve):
  try:
    # Only the existing manager subscriptions can attest Park for networking.
    if not viewer.connection_allowed():
      return
    viewer.park_lost = asyncio.Event()
    lost = asyncio.create_task(viewer.park_lost.wait())
    service = asyncio.create_task(serve())
    try:
      while not service.done():
        done, _ = await asyncio.wait((service, lost), timeout=PARK_CHECK_SECONDS)
        if done or not viewer.connection_allowed():
          break
    finally:
      lost.cancel()
      service.cancel()
      with contextlib.suppress(asyncio.CancelledError):
        await service
  finally:
    viewer.park_lost = None
    await viewer._release_audio_wait()
    viewer.close()


async def _close_runner(runner):
  # Graceful HTTP shutdown alone can retain a keepalive, a partial-body
  # POST, or pending media writes after the Park witness has been lost.
  if runner.server is not None:
    for connection in runner.server.connections:
      if connection.transport is not None:
        connection.transport.abort()
  await runner.cleanup()


async def _serve_hotspot(store, viewer, interface, poll):
  pair = store.read_pair()
  if not pair:
    return
  camera.clear_camera_lease()
  runner = udp = tls = None
  bound = None
  gateway, last_beacon, last_cert_check = None, 0., 0.
  loop = asyncio.get_running_loop()
  try:
    while True:
      store.recover()
      current_pair = store.read_pair()
      if not current_pair:
        # Pair rotation briefly hides both old and new auth while its journal
        # is being committed. Recover under the store lock before deciding to exit.
        store.recover()
        current_pair = store.read_pair()
      if not current_pair:
        if store.file.exists():
          await asyncio.sleep(poll)
          continue
        break
      identity_changed = current_pair["vehicle"] != pair["vehicle"] or current_pair["ca"] != pair["ca"]
      pair = current_pair
      found = interface_ipv4(interface)
      address, network = found if found else (None, None)
      next_gateway = default_gateway(interface, network) if network is not None else None
      if address != bound or (address is not None and runner is None) or identity_changed:
        if runner is not None:
          await _close_runner(runner)
          runner = None
        if udp is not None:
          udp.close()
          udp = None
        if bound is not None:
          viewer.stop()
        bound, gateway = address, next_gateway
        if address is not None:
          if not viewer.connection_allowed():
            return
          config.make_hotspot_certificate(store, address)
          tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
          tls.minimum_version = ssl.TLSVersion.TLSv1_2
          tls.load_cert_chain(store.root / "hotspot-server.pem")
          if not viewer.connection_allowed():
            return
          runner = web.AppRunner(app_for(store, viewer, address, close_viewer=False,
                                          hotspot_port=config.PUBLIC_PORT), access_log=None,
                                 handler_cancellation=True, shutdown_timeout=0.2)
          await runner.setup()
          site = web.TCPSite(runner, str(address), config.PUBLIC_PORT, ssl_context=tls)
          try:
            await site.start()
          except OSError as error:
            await _close_runner(runner)
            runner = None
            if error.errno not in (errno.EADDRNOTAVAIL, errno.EADDRINUSE):
              raise
          else:
            last_cert_check = time.monotonic()
      elif address is not None and runner is not None:
        if next_gateway != gateway:
          gateway = next_gateway
          last_beacon = 0.
      if runner is not None and udp is None and address is not None:
        if not viewer.connection_allowed():
          return
        try:
          protocol = HotspotDiscovery(pair["vehicle"], network, parked=viewer.connection_allowed)
          udp = await open_hotspot_udp(loop, address, interface, protocol)
        except OSError:
          udp = None
      if runner is not None and udp is not None and gateway is not None and time.monotonic() - last_beacon >= 3.0:
        if not viewer.connection_allowed():
          return
        udp.sendto(f"PV5-PARK/1 HERE {pair['vehicle']} 8443".encode("ascii"), (str(gateway), 38449))
        offer = hotspot_offer(store, pair)
        if offer is not None:
          udp.sendto(offer, (str(gateway), 38449))
        last_beacon = time.monotonic()
      if runner is not None and address is not None and time.monotonic() - last_cert_check >= 86400:
        config.make_hotspot_certificate(store, address)
        tls.load_cert_chain(store.root / "hotspot-server.pem")
        last_cert_check = time.monotonic()
      await asyncio.sleep(poll)
  finally:
    if udp is not None:
      udp.close()
    if runner is not None:
      await _close_runner(runner)


async def run_owner(store, viewer=None):
  viewer = viewer or Viewer()
  await _run_parked(viewer, lambda: _serve_owner(store, viewer))


async def _serve_owner(store, viewer):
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
  runner = web.AppRunner(app_for(store, viewer, close_viewer=False), access_log=None,
                        handler_cancellation=True, shutdown_timeout=0.2)
  await runner.setup()
  try:
    # A private Wi-Fi or VPN address may become available after manager starts.
    while viewer.connection_allowed():
      site = web.TCPSite(runner, bind, port, ssl_context=tls)
      try:
        await site.start()
      except OSError as error:
        await site.stop()
        if error.errno not in (errno.EADDRNOTAVAIL, errno.EADDRINUSE):
          raise
        await asyncio.sleep(5)
        current = store.read()
        if any(current.get(key) != state.get(key) for key in ("transport", "origin", "bind", "owner")):
          return
      else:
        await asyncio.Future()
  finally:
    await _close_runner(runner)


def main():
  hotspot = config.HotspotStore()
  hotspot.recover()
  if hotspot.read_pair():
    asyncio.run(run_hotspot(hotspot))
    return
  store = config.OwnerStore()
  if store.read():
    asyncio.run(run_owner(store))


if __name__ == "__main__":
  main()
