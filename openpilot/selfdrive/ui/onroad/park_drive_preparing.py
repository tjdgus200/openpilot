"""Persistent comma display while the PV5 driving stack resumes from deep Park."""

from openpilot.selfdrive.ui.onroad.park_registration_display import _fresh
from openpilot.system.parkview.status import DEVICE_MAX_AGE_NS, STATE_MAX_AGE_NS, _is_pv5

MANAGER_MAX_AGE_NS = 1_500_000_000
WAKE_LINES = ("주행 보조 준비 중", "조향 및 크루즈 보조 일시 중지", "전방을 주시하고 직접 운전하세요")


def park_drive_preparing(ui_state, now):
  # Both publishers attest that this transition came from real PV5 deep Park.
  # The hardware status can arrive before the first manager status.
  cp = ui_state.CP
  if cp is not None and not _is_pv5(cp):
    return False
  sm = ui_state.sm
  device = _fresh(sm, "deviceState", now, DEVICE_MAX_AGE_NS)
  if not getattr(device, "pv5ParkWakePending", False):
    manager = _fresh(sm, "managerState", now, MANAGER_MAX_AGE_NS)
    if not getattr(manager, "pv5ParkDrivePreparing", False):
      return False

  selfdrive = _fresh(sm, "selfdriveState", now, STATE_MAX_AGE_NS)
  control = _fresh(sm, "carControl", now, STATE_MAX_AGE_NS)
  active = (getattr(selfdrive, "enabled", False) or getattr(selfdrive, "active", False)
            or getattr(control, "latActive", False) or getattr(control, "longActive", False))
  return not active


def render_park_drive_preparing(ui_state, app, *, preparing, critical):
  if preparing and not critical and ui_state.critical_alert_rendered_frame != app.frame:
    _draw_park_drive_preparing(app)


def _draw_park_drive_preparing(app):
  import pyray as rl
  from openpilot.system.ui.lib.application import FONT_SCALE, FontWeight
  from openpilot.system.ui.lib.text_draw import draw_text_ui_style

  width = app.width * 0.78
  height = app.height * 0.24
  center = app.width / 2
  top = app.height * 0.12
  rect = rl.Rectangle(center - width / 2, top, width, height)
  rl.draw_rectangle_rounded(rect, 0.10, 12, rl.Color(24, 25, 29, 255))
  font = app.font(FontWeight.BOLD)
  for line, offset, height_scale, width_scale, color in zip(
      WAKE_LINES, (0.10, 0.42, 0.66), (0.26, 0.19, 0.19), (0.09, 0.06, 0.05),
      (rl.Color(255, 219, 107, 255), rl.WHITE, rl.WHITE), strict=True):
    size = min(height * height_scale, width * width_scale) / FONT_SCALE
    draw_text_ui_style(line, center, top + height * offset, size, color, font=font, border_width=0,
                       shadow_offset=0, align="center_top", y_offset=0)
