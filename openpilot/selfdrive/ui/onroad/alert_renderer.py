import time
from openpilot.common.pv5_lane_departure_alert import (
  MODEL_LDW_ALERT, OEM_LDW_ALERT, OEM_LDW_TITLES, oem_ldw_alert_fresh,
  OEM_LDW_BSD_CRITICAL_ALERT, oem_ldw_bsd_critical_fresh,
)
from openpilot.common.hud_lane_change_complete import (
  draw_lane_change_complete, is_lane_change_complete_alert, lane_change_complete_fresh,
)
from openpilot.common.hud_scc_popup import draw_scc_info_popup
import pyray as rl
from dataclasses import dataclass
from openpilot.cereal import messaging, log
from openpilot.common.hud_attention_icon import DriverAttentionIcon, draw_driver_attention_icon
from openpilot.common.hud_driving_feedback import pv5_steering_warning
from openpilot.selfdrive.ui.ui_state import ui_state
from openpilot.system.hardware import TICI
from openpilot.system.ui.lib.application import gui_app, FontWeight, TextAlignment, TextAlignmentVertical
from openpilot.system.ui.lib.multilang import tr
from openpilot.system.ui.lib.text_measure import measure_text_cached
from openpilot.system.ui.widgets import Widget
from openpilot.system.ui.widgets.label import Label

AlertSize = log.SelfdriveState.AlertSize
AlertStatus = log.SelfdriveState.AlertStatus

ALERT_MARGIN = 40
ALERT_PADDING = 60
ALERT_LINE_SPACING = 45
ALERT_BORDER_RADIUS = 30

ALERT_FONT_SMALL = 66
ALERT_FONT_MEDIUM = 74
ALERT_FONT_BIG = 88

ALERT_HEIGHTS = {
  AlertSize.small: 271,
  AlertSize.mid: 420,
}


def pv5_attention_rect(viewport: rl.Rectangle, panel: rl.Rectangle) -> rl.Rectangle:
  """Center DM above the carrot HUD's largest lower-left device/speed box.

  Its existing anchor is viewport.bottom-230, with a 270px top extension.
  Leave another 20px gap. This applies only to the C3X PV5 noncritical DM panel.
  """
  width = min(panel.width, 1660.)
  bottom = min(panel.y + panel.height, viewport.y + viewport.height - 520.)
  top = max(viewport.y + ALERT_MARGIN, bottom - panel.height)
  return rl.Rectangle(viewport.x + (viewport.width - width) / 2, top, width, panel.height)

SELFDRIVE_STATE_TIMEOUT = 5  # Seconds
SELFDRIVE_UNRESPONSIVE_TIMEOUT = 10  # Seconds

# Constants
ALERT_COLORS = {
  AlertStatus.normal: rl.Color(0x15, 0x15, 0x15, 20),      # #151515 with alpha 0xF1 -> 20
  AlertStatus.userPrompt: rl.Color(0xDA, 0x6F, 0x25, 20),  # #DA6F25 with alpha 0xF1 -> 20
  AlertStatus.critical: rl.Color(0xC9, 0x22, 0x31, 20),    # #C92231 with alpha 0xF1 -> 20
}


@dataclass
class Alert:
  text1: str = ""
  text2: str = ""
  size: int = 0
  status: int = 0
  alert_type: str = ""


# Pre-defined alert instances
ALERT_STARTUP_PENDING = Alert(
  text1=tr("openpilot Unavailable"),
  text2=tr("Waiting to start"),
  size=AlertSize.mid,
  status=AlertStatus.normal,
)

ALERT_CRITICAL_TIMEOUT = Alert(
  text1=tr("TAKE CONTROL IMMEDIATELY"),
  text2=tr("System Unresponsive"),
  size=AlertSize.full,
  status=AlertStatus.critical,
)

ALERT_CRITICAL_REBOOT = Alert(
  text1=tr("System Unresponsive"),
  text2=tr("Reboot Device"),
  size=AlertSize.mid,
  status=AlertStatus.normal,
)


class AlertRenderer(Widget):
  def __init__(self):
    super().__init__()
    self.footer_clearance = 0.
    self.font_regular: rl.Font = gui_app.font(FontWeight.NORMAL)
    self.font_bold: rl.Font = gui_app.font(FontWeight.BOLD)
    self._attention_icon = DriverAttentionIcon()

    # font size is set dynamically
    self._full_text1_label = Label("", font_size=0, font_weight=FontWeight.BOLD, text_alignment=TextAlignment.CENTER,
                                   text_alignment_vertical=TextAlignmentVertical.TOP)
    self._full_text2_label = Label("", font_size=ALERT_FONT_BIG, text_alignment=TextAlignment.CENTER,
                                   text_alignment_vertical=TextAlignmentVertical.TOP)

  def get_alert(self, sm: messaging.SubMaster) -> Alert | None:
    """Generate the current alert based on selfdrive state."""
    ss = sm['selfdriveState']

    # Check if selfdriveState messages have stopped arriving
    recv_frame = sm.recv_frame['selfdriveState']
    if not sm.updated['selfdriveState']:
      time_since_onroad = time.monotonic() - ui_state.started_time

      # 1. Never received selfdriveState since going onroad
      waiting_for_startup = recv_frame < ui_state.started_frame
      if waiting_for_startup and time_since_onroad > 5:
        return ALERT_STARTUP_PENDING

      # 2. Lost communication with selfdriveState after receiving it
      if TICI and not waiting_for_startup:
        ss_missing = time.monotonic() - sm.recv_time['selfdriveState']
        if ss_missing > SELFDRIVE_STATE_TIMEOUT:
          if ss.enabled and (ss_missing - SELFDRIVE_STATE_TIMEOUT) < SELFDRIVE_UNRESPONSIVE_TIMEOUT:
            return ALERT_CRITICAL_TIMEOUT
          return ALERT_CRITICAL_REBOOT

    if ss.alertType == OEM_LDW_BSD_CRITICAL_ALERT and not oem_ldw_bsd_critical_fresh(sm, time.monotonic_ns()):
      return None

    title = ss.alertText1
    if (ss.alertType == OEM_LDW_ALERT or (ss.alertType == MODEL_LDW_ALERT and title in OEM_LDW_TITLES[1:])):
      if not oem_ldw_alert_fresh(sm, time.monotonic_ns()):
        if ss.alertType == OEM_LDW_ALERT:
          return None
        title = tr("Lane Departure Detected")

    # No alert if size is none
    if ss.alertSize == 0:
      return None

    # Don't get old alert
    if recv_frame < ui_state.started_frame:
      return None

    alert = Alert(text1=title, text2=ss.alertText2, size=ss.alertSize.raw, status=ss.alertStatus.raw,
                  alert_type=ss.alertType)
    if is_lane_change_complete_alert(alert):
      now = time.monotonic()
      cp = ui_state.CP
      if (not ui_state.started or cp is None or cp.notCar or cp.carFingerprint != 'KIA_PV5'
          or not sm.alive['selfdriveState'] or not sm.valid['selfdriveState']
          or not 0. <= now - sm.recv_time['selfdriveState'] <= .5
          or not lane_change_complete_fresh(ss, round(now * 1e9), sm)
          or pv5_steering_warning(sm, now, cp=cp, started_frame=ui_state.started_frame)):
        return None
    return alert

  def _render(self, rect: rl.Rectangle):
    alert = self.get_alert(ui_state.sm)
    alert_type = alert.alert_type if alert is not None and alert.status != AlertStatus.critical else ''
    icon_scale = self._attention_icon.scale(alert_type, time.monotonic())
    if not alert:
      return

    if draw_lane_change_complete(alert, rect, self._draw_lane_change_complete_text):
      return
    if draw_scc_info_popup(alert, rect, self._draw_scc_popup_text):
      return

    alert_rect = self._get_alert_rect(rect, alert.size)
    avoid_speed_panel = (bool(icon_scale) and alert.size != AlertSize.full
                         and getattr(ui_state.CP, 'carFingerprint', '') == 'KIA_PV5')
    if avoid_speed_panel:
      alert_rect = pv5_attention_rect(rect, alert_rect)
      # Keep DM copy readable over bright camera frames as well as at night.
      color = rl.Color(75, 35, 7, 245) if alert.status == AlertStatus.userPrompt else rl.Color(21, 25, 32, 245)
      rl.draw_rectangle_rounded(alert_rect, ALERT_BORDER_RADIUS / (min(alert_rect.width, alert_rect.height) / 2), 10, color)
    else:
      if alert.size in (AlertSize.small, AlertSize.mid) and alert.status != AlertStatus.critical and self.footer_clearance:
        # Keep the PV5 control-status tiles visible below ordinary banners.
        alert_rect.y -= min(self.footer_clearance, max(0., alert_rect.y - rect.y - ALERT_MARGIN))
      self._draw_background(alert_rect, alert)

    text_rect = rl.Rectangle(
      alert_rect.x + ALERT_PADDING,
      alert_rect.y + ALERT_PADDING,
      alert_rect.width - 2 * ALERT_PADDING,
      alert_rect.height - 2 * ALERT_PADDING
    )
    if icon_scale:
      icon_height = min(alert_rect.height * .60, alert_rect.width * .13, 176.)
      text_left = text_rect.x + icon_height * 1.16 + 30
      draw_driver_attention_icon(text_rect.x + icon_height * .58, alert_rect.y + alert_rect.height / 2,
                                 icon_height * icon_scale)
      text_rect.width -= text_left - text_rect.x
      text_rect.x = text_left
    self._draw_text(text_rect, alert, fit_width=avoid_speed_panel)
    if alert.status == AlertStatus.critical:
      ui_state.critical_alert_rendered_frame = gui_app.frame

  def _draw_lane_change_complete_text(self, box, text, title):
    font = self.font_bold if title else self.font_regular
    self._draw_centered(text, box, font, box.height * .80, fit_width=True)

  def _draw_scc_popup_text(self, box, text):
    padding = box.width * 0.04
    text_rect = rl.Rectangle(box.x + padding, box.y, box.width - 2 * padding, box.height)
    self._draw_centered(text, text_rect, self.font_bold, box.height * 0.36, fit_width=True)

  def _get_alert_rect(self, rect: rl.Rectangle, size: int) -> rl.Rectangle:
    if size == AlertSize.full:
      return rect

    h = ALERT_HEIGHTS.get(size, rect.height)
    return rl.Rectangle(rect.x + ALERT_MARGIN, rect.y + rect.height - h + ALERT_MARGIN,
                        rect.width - ALERT_MARGIN * 2, h - ALERT_MARGIN * 2)

  def _draw_background(self, rect: rl.Rectangle, alert: Alert) -> None:
    color = ALERT_COLORS.get(alert.status, ALERT_COLORS[AlertStatus.normal])

    if alert.size != AlertSize.full:
      roundness = ALERT_BORDER_RADIUS / (min(rect.width, rect.height) / 2)
      rl.draw_rectangle_rounded(rect, roundness, 10, color)
    else:
      rl.draw_rectangle_rec(rect, color)

  def _draw_text(self, rect: rl.Rectangle, alert: Alert, *, fit_width: bool = False) -> None:
    if alert.size == AlertSize.small:
      self._draw_centered(alert.text1, rect, self.font_bold, ALERT_FONT_MEDIUM, fit_width=fit_width)

    elif alert.size == AlertSize.mid:
      self._draw_centered(alert.text1, rect, self.font_bold, ALERT_FONT_BIG, center_y=False, fit_width=fit_width)
      rect.y += ALERT_FONT_BIG + ALERT_LINE_SPACING
      self._draw_centered(alert.text2, rect, self.font_regular, ALERT_FONT_SMALL, center_y=False, fit_width=fit_width)

    else:
      is_long = len(alert.text1) > 15
      font_size1 = 132 if is_long else 177

      top_offset = 200 if is_long or '\n' in alert.text1 else 270
      title_rect = rl.Rectangle(rect.x, rect.y + top_offset, rect.width, 600)
      self._full_text1_label.set_font_size(font_size1)
      self._full_text1_label.set_text(alert.text1)
      self._full_text1_label.render(title_rect)

      bottom_offset = 361 if is_long else 420
      subtitle_rect = rl.Rectangle(rect.x, rect.y + rect.height - bottom_offset, rect.width, 300)
      self._full_text2_label.set_text(alert.text2)
      self._full_text2_label.render(subtitle_rect)

  def _draw_centered(self, text, rect, font, font_size, center_y=True, color=rl.WHITE, *, fit_width=False) -> None:
    text_size = measure_text_cached(font, text, font_size)
    if fit_width and text_size.x > rect.width:
      font_size = max(1., font_size * max(1., rect.width) / text_size.x)
      text_size = measure_text_cached(font, text, font_size)
    x = rect.x + (rect.width - text_size.x) / 2
    y = rect.y + ((rect.height - text_size.y) / 2 if center_y else 0)
    rl.draw_text_ex(font, text, rl.Vector2(x, y), font_size, 0, color)
