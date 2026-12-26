#!/usr/bin/env python3
import gc
import time

import pyray as rl

from openpilot.system.hardware import HARDWARE, TICI
from openpilot.common.realtime import set_core_affinity
from openpilot.common.display_scheduling import DisplayScheduler
from openpilot.selfdrive.ui.carrot_ui_sched import ensure_ui_sched_other
from openpilot.system.ui.lib.application import RECORD, FontWeight, gui_app
from openpilot.selfdrive.ui.ui_state import device, ui_state
from openpilot.selfdrive.ui.impact_dashcam import ImpactDashcamPrompt
from openpilot.selfdrive.ui.critical_alert import draw_critical_alert, uses_pv5_critical_alert
from openpilot.selfdrive.ui.onroad.park_drive_preparing import park_drive_preparing, render_park_drive_preparing
from openpilot.selfdrive.ui.onroad.park_registration_display import ParkRegistrationDisplay

BIG_UI = gui_app.big_ui()


def main():
  # C3/C3X can use core7 as well as little cores and core6.
  # C4 retains core6; all onroad UI workers remain SCHED_OTHER/nice19.
  c3 = TICI and HARDWARE.get_device_type() in ('tici', 'tizi')
  scheduler = DisplayScheduler(6, enabled=TICI, include_little=c3, extra_onroad_cores=(7,) if c3 else ())
  # GC는 계속 끈다 — 기존 config_realtime_process가 하던 GC pause(프레임
  # 히치) 방지는 유지해야 한다.
  gc.disable()
  # Offroad power-save offlines cores4..7; bootstrap on always-online core0.
  set_core_affinity([0])
  # SCHED_OTHER 계약 명시 적용 + readback 검증 (실패는 fail-stop)
  ensure_ui_sched_other()
  scheduler.update(False, force=True)

  cp = ui_state.CP
  if c3 and cp is not None and not cp.notCar and cp.carFingerprint == 'KIA_PV5':
    # The boot spinner explicitly loads this atlas in its separate process.
    gui_app.init_window("UI", font_weights=tuple(weight for weight in FontWeight if weight != FontWeight.PRETENDARD), defer_unifont=True)
  else:
    gui_app.init_window("UI")
  # Import only the selected display tree. The unselected UI implementation
  # pulls in a large widget/resource graph during every process startup.
  if BIG_UI:
    from openpilot.selfdrive.ui.layouts.main import MainLayout
    layout = MainLayout()
  else:
    from openpilot.selfdrive.ui.mici.layouts.main import MiciMainLayout
    layout = MiciMainLayout()
  impact_prompt = ImpactDashcamPrompt()
  park_registration_display = ParkRegistrationDisplay()

  for rendered in gui_app.render():
    was_parked = ui_state.park_telemetry_only or ui_state.park_offroad
    ui_state.update(update_device=False)
    if was_parked or ui_state.park_telemetry_only or ui_state.park_offroad:
      layout.discard_record_command(ui_state.sm)
    scheduler.update(ui_state.started)
    critical_drawn = rendered and draw_critical_alert(ui_state)
    pv5_critical_visible = None
    if uses_pv5_critical_alert(ui_state):
      # The regular onroad timeout alert can outlast the fullscreen timeout layer.
      pv5_critical_visible = (ui_state.started and rendered
                              and (critical_drawn or ui_state.critical_alert_rendered_frame == gui_app.frame))
    now = time.monotonic()
    preparing = c3 and park_drive_preparing(ui_state, now)
    device.update(pv5_critical_alert_visible=pv5_critical_visible, pv5_park_drive_preparing=preparing)
    if rendered and not critical_drawn:
      impact_prompt.render()
    if rendered and c3:
      park_registration_display.render(ui_state, layout, gui_app, now,
                                       critical=critical_drawn, impact=bool(impact_prompt.notice), cli_recording=RECORD)
      render_park_drive_preparing(ui_state, gui_app, preparing=preparing, critical=critical_drawn)


if __name__ == "__main__":
  main()
