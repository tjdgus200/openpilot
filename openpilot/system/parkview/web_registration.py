"""Short-lived cabin confirmation for initial registration from Carrot Web."""
from __future__ import annotations

import hmac
import json
from pathlib import Path
import re
import secrets
import time

from openpilot.system.parkview import config

# Both the web server and the local display run as the device user. Keep the
# human-readable code off persistent storage and out of Params and web assets.
RUNTIME = Path("/dev/shm/pv5-park-web-registration")
CHALLENGE_SECONDS = 120
MAX_ATTEMPTS = 5
CODE = re.compile(r"[0-9]{6}\Z")
REQUEST_ID = re.compile(r"[0-9a-f]{32}\Z")


def _save(store, state):
  store.put(store.file, json.dumps(state, separators=(",", ":")).encode("ascii"))


def _active(state):
  expires = state.get("until")
  return isinstance(expires, (float, int)) and 0 < expires - time.monotonic() <= CHALLENGE_SECONDS


def _check_available():
  # Advisory check before asking the driver to read a code. The authoritative
  # owner/slot check still runs under the registration locks at confirmation.
  if (config.ROOT / "owner.json").exists():
    raise ValueError("Another viewer transport is configured")
  hotspot = config.HotspotStore(config.ROOT)
  if hotspot.read_auth().get("refresh"):
    raise FileExistsError("A phone is already enrolled")


def start_challenge(binding):
  store = config.OwnerStore(RUNTIME)
  with store.locked():
    _check_available()
    state = store.read()
    if _active(state) and not state.get("fingerprint"):
      if state.get("binding") != binding or state.get("attempts", 0) >= MAX_ATTEMPTS:
        raise BlockingIOError("Please wait until the current challenge expires")
      return state["request"]
    request_id = secrets.token_hex(16)
    state = {"request": request_id, "binding": binding, "code": f"{secrets.randbelow(1000000):06d}",
             "until": time.monotonic() + CHALLENGE_SECONDS, "attempts": 0}
    _save(store, state)
    return request_id


def display_code():
  # Atomic replacement permits a nonblocking, read-only lookup in the UI.
  state = config.OwnerStore(RUNTIME).read()
  code = state.get("code")
  if (_active(state) and state.get("attempts", MAX_ATTEMPTS) < MAX_ATTEMPTS
      and not state.get("fingerprint") and isinstance(code, str) and CODE.fullmatch(code)):
    return code
  return None


def confirm_challenge(binding, request_id, code):
  if not isinstance(request_id, str) or not REQUEST_ID.fullmatch(request_id):
    raise PermissionError("Invalid registration request")
  store = config.OwnerStore(RUNTIME)
  with store.locked():
    state = store.read()
    if not _active(state):
      raise TimeoutError("Registration code expired")
    if state.get("binding") != binding or not hmac.compare_digest(request_id, state["request"]):
      raise PermissionError("Different registration request")
    if state["attempts"] >= MAX_ATTEMPTS:
      raise BlockingIOError("Too many attempts")
    if not isinstance(code, str) or not CODE.fullmatch(code) or not hmac.compare_digest(code, state["code"]):
      state["attempts"] += 1
      _save(store, state)
      raise PermissionError("Incorrect code")
    if not state.get("fingerprint"):
      state["fingerprint"] = config.open_phone_registration()
      _save(store, state)
    return state["fingerprint"]
