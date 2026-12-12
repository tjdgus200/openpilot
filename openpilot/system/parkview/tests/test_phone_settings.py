"""Check the local registration action and its vehicle and park admission gates."""
from types import SimpleNamespace

from openpilot.selfdrive.ui.layouts.settings import device
from openpilot.system.parkview import config


def test_local_registration_action(monkeypatch, tmp_path):
  cp = SimpleNamespace(brand="hyundai", carFingerprint="KIA_PV5", notCar=False)
  state = SimpleNamespace(CP=cp, engaged=False, is_offroad=lambda: True, park_telemetry_only=False)
  monkeypatch.setattr(device, "ui_state", state)
  messages = []
  monkeypatch.setattr(device, "gui_app", SimpleNamespace(push_widget=messages.append))
  monkeypatch.setattr(device, "alert_dialog", lambda message: message)
  monkeypatch.setattr(config, "ROOT", tmp_path / "viewer")
  layout = device.DeviceLayout.__new__(device.DeviceLayout)

  layout._open_park_phone()
  store = config.HotspotStore(config.ROOT)
  assert store.fingerprint() in messages.pop()
  assert store.claim(store.read_pair()["vehicle"], "a" * 43)
  original_auth = store.auth_file.read_bytes()
  layout._open_park_phone()
  assert "이미 등록" in messages.pop() and store.auth_file.read_bytes() == original_auth

  state.is_offroad = lambda: False
  layout._open_park_phone()
  assert messages == []
  state.park_telemetry_only = True
  assert layout._park_phone_available()
  state.engaged = True
  layout._open_park_phone()
  assert messages == []
  state.engaged = False
  for other in (None, SimpleNamespace(brand="hyundai", carFingerprint="OTHER", notCar=False),
                SimpleNamespace(brand="hyundai", carFingerprint="KIA_PV5", notCar=True)):
    state.CP = other
    assert not layout._is_pv5()
    layout._open_park_phone()
    assert messages == []
