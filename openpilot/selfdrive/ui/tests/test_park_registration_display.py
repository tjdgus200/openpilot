import importlib.util
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

DISPLAY_MODULE = Path(__file__).parents[1] / "onroad" / "park_registration_display.py"
SPEC = importlib.util.spec_from_file_location("park_registration_display_under_test", DISPLAY_MODULE)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)
ParkRegistrationDisplay = MODULE.ParkRegistrationDisplay


class Samples(NS):
  def __getitem__(self, key):
    return self.data[key]


def parked_ui(**overrides):
  now = 10.0
  car = NS(gearShifter="park", canValid=True, canTimeout=False, standstill=True, vEgo=0.0, vEgoRaw=0.0,
           gasPressed=False, stockAeb=False, cruiseState=NS(enabled=False))
  control = NS(enabled=False, latActive=False, longActive=False)
  sd = NS(enabled=False, active=False, state="disabled", alertStatus="normal")
  device = NS(started=True)
  sm = Samples(seen={key: True for key in ("deviceState", "carState", "carControl", "selfdriveState")},
          valid={key: True for key in ("deviceState", "carState", "carControl", "selfdriveState")},
          alive={key: True for key in ("deviceState", "carState", "carControl", "selfdriveState")},
          recv_frame={key: 1 for key in ("deviceState", "carState", "carControl", "selfdriveState")},
          recv_time={key: now for key in ("deviceState", "carState", "carControl", "selfdriveState")},
          logMonoTime={key: int(now * 1e9) for key in ("deviceState", "carState", "carControl", "selfdriveState")},
          data={"deviceState": device, "carState": car, "carControl": control, "selfdriveState": sd})
  ui = NS(CP=NS(notCar=False, passive=False, brand="hyundai", carFingerprint="KIA_PV5"),
          started=True, engaged=False, ignition=True, park_offroad=False, started_frame=1, sm=sm)
  for target, changes in ((car, overrides.get("car", {})), (control, overrides.get("control", {})),
                          (sd, overrides.get("sd", {})), (device, overrides.get("device", {})),
                          (ui, overrides.get("ui", {}))):
    for key, value in changes.items():
      setattr(target, key, value)
  return ui


def refresh(ui, now, *, device_time=None):
  for name in ("carState", "carControl", "selfdriveState"):
    ui.sm.logMonoTime[name] = int(now * 1e9)
    ui.sm.recv_time[name] = now
  stamp = now if device_time is None else device_time
  ui.sm.logMonoTime["deviceState"] = int(stamp * 1e9)
  ui.sm.recv_time["deviceState"] = stamp


def test_reads_only_for_fresh_admitted_pv5_park_and_rate_limits():
  reads = []
  display = ParkRegistrationDisplay(lambda: reads.append(1) or "012345")
  ui = parked_ui()
  assert display.update(ui, 10.0) == "012345"
  refresh(ui, 10.5, device_time=10.0)  # deviceState is a 2 Hz publisher
  assert display.update(ui, 10.5) == "012345"
  assert len(reads) == 1
  refresh(ui, 11.0, device_time=10.5)
  assert display.update(ui, 11.0) == "012345"
  assert len(reads) == 2

  ui.sm["carState"].gearShifter = "drive"
  assert display.update(ui, 11.1) is None
  assert len(reads) == 2
  ui.sm["carState"].gearShifter = "park"
  refresh(ui, 11.2)
  assert display.update(ui, 11.2) == "012345"
  assert len(reads) == 3


def test_identity_stale_state_alert_and_capture_suppress_reads_and_clear_code():
  reads = []
  display = ParkRegistrationDisplay(lambda: reads.append(1) or "654321")
  ui = parked_ui()
  assert display.update(ui, 10.0) == "654321"
  refresh(ui, 10.1)
  assert display.update(ui, 10.1, alert_active=True) is None
  assert len(reads) == 1
  refresh(ui, 10.2)
  assert display.update(ui, 10.2) is None  # hidden challenge waits for the next 1 Hz read
  refresh(ui, 11.0)
  assert display.update(ui, 11.0) == "654321"
  refresh(ui, 11.1)
  ui.sm.valid["carState"] = False
  assert display.update(ui, 11.1) is None
  assert len(reads) == 2

  ui = parked_ui(ui={"CP": NS(notCar=False, passive=False, brand="hyundai", carFingerprint="OTHER")})
  refresh(ui, 11.2)
  assert display.update(ui, 11.2) is None
  assert len(reads) == 2


def test_bad_or_expired_challenge_result_clears_cached_code():
  values = iter(("123456", "12345", None))
  display = ParkRegistrationDisplay(lambda: next(values))
  ui = parked_ui()
  assert display.update(ui, 10.0) == "123456"
  refresh(ui, 11.0)
  assert display.update(ui, 11.0) is None
  refresh(ui, 12.0)
  assert display.update(ui, 12.0) is None


def test_offroad_park_uses_hardwared_attestation_and_revokes_on_wake_pending():
  reads = []
  display = ParkRegistrationDisplay(lambda: reads.append(1) or "101202")
  ui = parked_ui(ui={"CP": None, "started": False, "park_offroad": True},
                 device={"started": False, "pv5ParkOffroad": True, "pv5ParkWakePending": False})
  assert display.update(ui, 10.0) == "101202"
  refresh(ui, 10.1)
  ui.sm["deviceState"].pv5ParkWakePending = True
  assert display.update(ui, 10.1) is None
  assert len(reads) == 1


@pytest.mark.parametrize("screen", ["onroad", "settings"])
@pytest.mark.parametrize(("case", "visible"), [
  ("dashcam", True), ("no_alert", True), ("deep_park", True),
  ("user_prompt", False), ("critical", False), ("full", False), ("other_notice", False),
  ("timeout", False), ("record", False), ("cli_record", False), ("impact", False),
  ("modal", False), ("moving", False), ("expired", False),
  ("preparing_offroad", False), ("preparing_onroad", False),
  ("preparing_critical", False), ("preparing_regular_critical", False),
])
def test_code_in_cabin_frame(monkeypatch, tmp_path, screen, case, visible):
  import sys
  import time

  from openpilot.cereal import log
  from openpilot.selfdrive.ui import ui as cabin
  from openpilot.selfdrive.ui.onroad import alert_renderer, park_drive_preparing, park_registration_display
  from openpilot.system.parkview import config, web_registration

  # Start a real temporary challenge using the store shared with the portal.
  monkeypatch.setattr(config, "ROOT", tmp_path / "viewer")
  monkeypatch.setattr(web_registration, "RUNTIME", tmp_path / "challenge")
  issued_at = 1000.0
  monkeypatch.setattr(web_registration, "time", NS(monotonic=lambda: issued_at))
  web_registration.start_challenge("pc-hotspot")
  digits = web_registration.display_code()
  assert digits and len(digits) == 6
  if case == "expired":
    monkeypatch.setattr(web_registration, "time", NS(monotonic=lambda: issued_at + 121.0))

  state = parked_ui()
  state.park_telemetry_only = False
  state.started_frame = 0
  state.started_time = time.monotonic() - 20.0
  state.sm.updated = {"selfdriveState": True}
  if case == "deep_park":
    state.started, state.park_offroad = False, True
    state.sm["deviceState"].started = False
    state.sm["deviceState"].pv5ParkOffroad = True
  preparing = case.startswith("preparing_")
  state.critical_alert_rendered_frame = 1 if case == "preparing_regular_critical" else -1
  if case == "preparing_offroad":
    state.started = state.sm["deviceState"].started = False
    state.sm["deviceState"].pv5ParkWakePending = True
  elif preparing:
    state.sm.data["managerState"] = NS(pv5ParkDrivePreparing=True)
    state.sm.valid["managerState"] = True
  if case == "moving" or preparing:
    state.sm["carState"].gearShifter = "drive"
  sd = log.SelfdriveState.new_message()
  sd.state = "disabled"
  sd.alertType = "other/permanent" if case == "other_notice" else "dashcamMode/permanent"
  sd.alertSize = {"full": "full", "no_alert": "none"}.get(case, "small")
  sd.alertStatus = {"user_prompt": "userPrompt", "critical": "critical"}.get(case, "normal")
  if case == "no_alert":
    sd.alertType = ""
  state.sm.data["selfdriveState"] = sd
  def update_state(**kwargs):
    now = time.monotonic()
    refresh(state, now)
    if "managerState" in state.sm.data:
      state.sm.logMonoTime["managerState"] = int(now * 1e9)
  state.update = update_state
  monkeypatch.setattr(alert_renderer, "ui_state", state)
  road = NS(alert_renderer=object.__new__(alert_renderer.AlertRenderer))
  if case == "timeout":
    road.alert_renderer = NS(get_alert=lambda sm: alert_renderer.ALERT_CRITICAL_REBOOT)
  layout = NS(_current_mode=1 if screen == "settings" else 2, _layouts={0: NS(current_state=0), 2: road},
              discard_record_command=lambda sm: None)
  gui = NS(width=2160, height=1080, frame=1, render=lambda: iter((True,)),
           init_window=lambda *args, **kwargs: None, is_recording=lambda: case == "record",
           get_active_widget=lambda: None if case == "modal" else layout)
  # One C3X frame, without taking ownership of the PC display or scheduler.
  monkeypatch.setattr(cabin, "TICI", True)
  monkeypatch.setattr(cabin, "BIG_UI", True)
  monkeypatch.setattr(cabin, "HARDWARE", NS(get_device_type=lambda: "tizi"))
  monkeypatch.setattr(cabin, "gc", NS(disable=lambda: None))
  monkeypatch.setattr(cabin, "set_core_affinity", lambda cpus: None)
  monkeypatch.setattr(cabin, "ensure_ui_sched_other", lambda: None)
  monkeypatch.setattr(cabin, "DisplayScheduler", lambda *args, **kwargs: NS(update=lambda *a, **kw: None))
  monkeypatch.setattr(cabin, "gui_app", gui)
  monkeypatch.setitem(sys.modules, "openpilot.selfdrive.ui.layouts.main", NS(MainLayout=lambda: layout))
  monkeypatch.setattr(cabin, "ImpactDashcamPrompt", lambda: NS(render=lambda: None, notice=case == "impact"))
  device_updates = []
  monkeypatch.setattr(cabin, "device", NS(update=lambda **kwargs: device_updates.append(kwargs)))
  monkeypatch.setattr(cabin, "ui_state", state)
  fullscreen_critical = case in ("critical", "preparing_critical")
  monkeypatch.setattr(cabin, "draw_critical_alert", lambda state: fullscreen_critical)
  monkeypatch.setattr(cabin, "uses_pv5_critical_alert", lambda state: True)
  monkeypatch.setattr(cabin, "RECORD", case == "cli_record", raising=False)
  drawn = []
  def draw(rect, code):
    drawn.append(code == digits and rect.width == gui.width and rect.height == gui.height)
  monkeypatch.setattr(park_registration_display, "draw_park_registration_code", draw)
  preparing_draws = []
  monkeypatch.setattr(park_drive_preparing, "_draw_park_drive_preparing", preparing_draws.append)
  cabin.main()
  assert drawn == ([True] if visible else [])
  critical = fullscreen_critical or case == "preparing_regular_critical"
  assert preparing_draws == ([gui] if preparing and not critical else [])
  assert device_updates == [{
    "pv5_park_drive_preparing": preparing,
    "pv5_critical_alert_visible": critical,
  }]
