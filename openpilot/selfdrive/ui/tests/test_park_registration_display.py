import ast
import importlib.util
from pathlib import Path
from types import SimpleNamespace as NS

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


def test_shared_live_ui_hook_covers_home_settings_and_park_but_yields_alerts_and_capture():
  path = Path(__file__).parents[1] / "ui.py"
  tree = ast.parse(path.read_text(encoding="utf-8"))
  main = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "main")
  source = ast.unparse(main)
  assert source.count("park_registration_display.update") == 2
  assert source.count("draw_park_registration_code") == 1
  assert "gui_app.is_recording()" in source
  assert "gui_app.get_active_widget() is not layout" in source
  assert "critical_drawn" in source and "impact_prompt.notice" in source
  assert "onroad.alert_renderer.get_alert(ui_state.sm)" in source
  assert "home.current_state" in source
