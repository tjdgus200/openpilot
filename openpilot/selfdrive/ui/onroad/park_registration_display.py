"""Park-only display for a short-lived phone registration challenge."""
from __future__ import annotations

import re

from openpilot.system.parkview.status import (
  CAR_MAX_AGE_NS, DEVICE_MAX_AGE_NS, STATE_MAX_AGE_NS, _is_pv5, _park_admitted,
)

CODE_RE = re.compile(r"[0-9]{6}\Z")


def _fresh(sm, name, now, max_age_ns):
  try:
    stamp = sm.logMonoTime[name]
    now_ns = int(now * 1e9)
    if not sm.valid[name] or not isinstance(stamp, int) or not 0 < stamp <= now_ns or now_ns - stamp >= max_age_ns:
      return None
    return sm[name]
  except (AttributeError, KeyError, TypeError):
    return None


def admitted_park(ui_state, now):
  """Require fresh PV5 Park evidence before any challenge file is read."""
  cp = getattr(ui_state, "CP", None)
  if cp is not None and not _is_pv5(cp):
    return False

  sm = getattr(ui_state, "sm", None)
  if sm is None:
    return False
  if not getattr(ui_state, "started", False):
    # hardwared emits this identity-attested bit only for the admitted PV5
    # offroad Park session. It remains available after carState stops.
    if not getattr(ui_state, "park_offroad", False):
      return False
    device = _fresh(sm, "deviceState", now, DEVICE_MAX_AGE_NS)
    if device is None or getattr(device, "pv5ParkWakePending", False):
      return False
    car = _fresh(sm, "carState", now, CAR_MAX_AGE_NS)
    control = _fresh(sm, "carControl", now, STATE_MAX_AGE_NS)
    sd = _fresh(sm, "selfdriveState", now, STATE_MAX_AGE_NS)
    return _park_admitted(device, car, control, sd, ignition=bool(getattr(ui_state, "ignition", False)))

  if cp is None or getattr(ui_state, "engaged", True):
    return False
  # Avoid touching freshness maps on the ordinary moving path. The current
  # CarState is cheap to inspect and is independently age-checked below.
  try:
    if str(sm["carState"].gearShifter) != "park":
      return False
  except (AttributeError, KeyError, TypeError):
    return False
  device = _fresh(sm, "deviceState", now, DEVICE_MAX_AGE_NS)
  car = _fresh(sm, "carState", now, CAR_MAX_AGE_NS)
  control = _fresh(sm, "carControl", now, STATE_MAX_AGE_NS)
  sd = _fresh(sm, "selfdriveState", now, STATE_MAX_AGE_NS)
  return _park_admitted(device, car, control, sd, ignition=bool(getattr(ui_state, "ignition", False)))


class ParkRegistrationDisplay:
  """Rate-limit challenge reads and revoke a cached code on every unsafe frame."""

  def __init__(self, code_reader=None):
    self._code_reader = code_reader
    self._next_read = 0.0
    self._code = None

  def update(self, ui_state, now, *, alert_active=False):
    parked = admitted_park(ui_state, now)
    if alert_active or not parked:
      self._code = None
      # A non-Park frame invalidates the throttle too, so a later Park entry
      # gets a fresh read immediately.
      if not parked:
        self._next_read = 0.0
      return None

    if now >= self._next_read:
      self._next_read = now + 1.0
      try:
        if self._code_reader is None:
          from openpilot.system.parkview.web_registration import display_code
          reader = display_code
        else:
          reader = self._code_reader
        code = reader()
        self._code = code if isinstance(code, str) and CODE_RE.fullmatch(code) else None
      except (OSError, RuntimeError, ValueError):
        self._code = None
    return self._code


def draw_park_registration_code(rect, code):
  if code is None:
    return

  import pyray as rl
  from openpilot.system.ui.lib.application import FontWeight, gui_app
  from openpilot.system.ui.lib.text_draw import draw_text_ui_style

  width = min(rect.width * 0.62, 900.)
  height = min(rect.height * 0.22, 250.)
  x = rect.x + (rect.width - width) / 2
  y = rect.y + rect.height * 0.14
  card = rl.Rectangle(x, y, width, height)
  rl.draw_rectangle_rounded(card, 0.08, 12, rl.Color(12, 22, 31, 238))
  font = gui_app.font(FontWeight.BOLD)
  draw_text_ui_style("웹 등록 코드", rect.x + rect.width / 2, y + height * 0.12,
                     height * 0.19, rl.WHITE, font=font, border_width=0, shadow_offset=0,
                     align="center_top", y_offset=0)
  draw_text_ui_style(code, rect.x + rect.width / 2, y + height * 0.34,
                     height * 0.37, rl.Color(255, 226, 106, 255), font=font,
                     border_width=0, shadow_offset=0, align="center_top", y_offset=0)
