from types import SimpleNamespace

import pytest

from openpilot.selfdrive.ui.onroad import park_drive_preparing


class Samples(dict):
  pass


@pytest.mark.parametrize(
  "wake, preparing, device_stamp, manager_stamp, valid, started, fingerprint, critical, critical_frame, expected",
  [
    (True, False, 10.0, 0.0, True, False, "KIA_PV5", False, -1, True),
    (False, True, 10.0, 10.0, True, False, "KIA_PV5", False, -1, True),
    (False, True, 10.0, 10.0, True, True, "KIA_PV5", False, -1, True),
    (False, False, 10.0, 10.0, True, True, "KIA_PV5", False, -1, False),
    (True, True, 8.5, 8.5, True, False, "KIA_PV5", False, -1, False),
    (True, True, 11.0, 11.0, True, False, "KIA_PV5", False, -1, False),
    (True, True, 10.0, 10.0, False, False, "KIA_PV5", False, -1, False),
    (True, True, 10.0, 10.0, True, True, "OTHER", False, -1, False),
    (True, True, 10.0, 10.0, True, True, "KIA_PV5", True, -1, False),
    (True, True, 10.0, 10.0, True, True, "KIA_PV5", False, 3, False),
  ],
)
def test_park_resume_notice(monkeypatch, wake, preparing, device_stamp, manager_stamp, valid, started,
                            fingerprint, critical, critical_frame, expected):
  sm = Samples(deviceState=SimpleNamespace(pv5ParkWakePending=wake),
               managerState=SimpleNamespace(pv5ParkDrivePreparing=preparing))
  sm.valid = dict.fromkeys(sm, valid)
  sm.logMonoTime = {"deviceState": int(device_stamp * 1e9), "managerState": int(manager_stamp * 1e9)}
  cp = SimpleNamespace(notCar=False, brand="hyundai", carFingerprint=fingerprint)
  ui = SimpleNamespace(CP=cp, sm=sm, started=started, critical_alert_rendered_frame=critical_frame)
  app = SimpleNamespace(frame=3)
  draws = []
  monkeypatch.setattr(park_drive_preparing, "_draw_park_drive_preparing", draws.append)
  status = park_drive_preparing.park_drive_preparing(ui, 10.)
  park_drive_preparing.render_park_drive_preparing(ui, app, preparing=status, critical=critical)
  assert draws == ([app] if expected else [])


@pytest.mark.parametrize("service, field", [
  ("selfdriveState", "enabled"),
  ("selfdriveState", "active"),
  ("carControl", "latActive"),
  ("carControl", "longActive"),
])
def test_fresh_active_stack_suppresses_resume_notice(service, field):
  sm = Samples(managerState=SimpleNamespace(pv5ParkDrivePreparing=True))
  sm[service] = SimpleNamespace(**{field: True})
  sm.valid = dict.fromkeys(sm, True)
  sm.logMonoTime = dict.fromkeys(sm, 10_000_000_000)
  ui = SimpleNamespace(CP=None, sm=sm)
  assert not park_drive_preparing.park_drive_preparing(ui, 10.)
  sm.logMonoTime[service] = 8_500_000_000
  assert park_drive_preparing.park_drive_preparing(ui, 10.)
  sm.logMonoTime[service] = 10_000_000_000
  sm.valid[service] = False
  assert park_drive_preparing.park_drive_preparing(ui, 10.)
