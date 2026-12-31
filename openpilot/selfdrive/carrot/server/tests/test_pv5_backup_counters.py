import json

import pytest

from openpilot.selfdrive.carrot.server.services import params as params_service


@pytest.mark.parametrize(("identity", "device_type", "protected"), [
  (("hyundai", "KIA_PV5", False, False), "tici", True),
  (("hyundai", "KIA_PV5", False, False), "tizi", True),
  (("hyundai", "KIA_PV5", False, False), "mici", False),
  (("hyundai", "KIA_EV9", False, False), "tizi", False),
  (("hyundai", "KIA_PV5", True, False), "tizi", False),
  (("hyundai", "KIA_PV5", False, True), "tizi", False),
  (None, "tizi", False),
])
def test_pv5_device_counters_stay_local_on_backup_and_restore(monkeypatch, tmp_path, identity, device_type, protected):
  from openpilot.selfdrive.carrot.server.services import param_changes, settings
  from openpilot.system.hardware import HARDWARE

  counters = {
    "RouteCount": "12", "LastUpdateRouteCount": "11",
    "UptimeOnroad": "125.25", "UptimeOffroad": "90.5", "LastUpdateUptimeOnroad": "124.25",
  }
  current = counters | {"DriverMonitoringMode": "0"}
  old = dict.fromkeys(counters, "0") | {"DriverMonitoringMode": "1"}

  class TestKind:
    BOOL = "bool"
    INT = "int"
    FLOAT = "float"
    TIME = "time"
    STRING = "string"
    JSON = "json"
    BYTES = "bytes"

  class TestParams:
    def all_keys(self):
      return list(current)

    def get_type(self, key):
      return TestKind.FLOAT if "Uptime" in key else TestKind.INT

    def get_default_value(self, key):
      return "0"

    def get(self, key, **kwargs):
      return current.get(key)

  writes = []
  monkeypatch.setattr(settings, "_current_car_params_identity", lambda params: identity)
  monkeypatch.setattr(HARDWARE, "get_device_type", lambda: device_type)
  monkeypatch.setattr(params_service, "HAS_PARAMS", True)
  monkeypatch.setattr(params_service, "Params", TestParams)
  monkeypatch.setattr(params_service, "ParamKeyType", TestKind)
  monkeypatch.setattr(params_service, "get_param_values", lambda *args: current)
  monkeypatch.setattr(params_service, "_catalog_definitions", dict)
  monkeypatch.setattr(params_service, "set_param_value", lambda key, *args: writes.append(key))
  monkeypatch.setattr(param_changes, "append_param_change", lambda *args, **kwargs: None)

  path = tmp_path / "backup.json"
  path.write_text(json.dumps(old), encoding="utf-8")
  old_qr = params_service._build_params_qr_payload_v4(old)
  assert params_service.parse_params_qr_payload(old_qr["payload"]) == old

  exported = {"DriverMonitoringMode"} if protected else set(current)
  assert params_service.get_all_param_values_for_backup().keys() == exported
  assert params_service.read_param_backup_values(str(path)).keys() == exported
  new_qr = params_service.build_params_qr_payload(old)
  assert params_service.parse_params_qr_payload(new_qr["payload"]).keys() == exported

  result = params_service.restore_param_values_validated(old, selected_keys=list(counters))
  assert result["preview"]["summary"]["skipped"] == (len(counters) if protected else 0)
  assert result["result"]["ok_cnt"] == (0 if protected else len(counters))
  assert set(writes) == (set() if protected else counters.keys())

  writes.clear()
  result = params_service.restore_param_values_from_backup(old)
  assert result["ok_cnt"] == len(exported)
  assert set(writes) == exported
