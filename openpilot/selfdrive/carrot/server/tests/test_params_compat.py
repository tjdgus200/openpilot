import json
from pathlib import Path

import pytest

from openpilot.common import pv5_steer_recovery_params as recovery
from openpilot.selfdrive.carrot import carrot_navi
from openpilot.selfdrive.carrot.server.services import params as params_service


class FakeUnknownKeyName(Exception):
  pass


class StaleParams:
  def __init__(self, root: Path) -> None:
    self.root = root

  def get_type(self, key: str):
    raise FakeUnknownKeyName(key)

  def get(self, key: str):
    raise FakeUnknownKeyName(key)

  def get_int(self, key: str):
    raise FakeUnknownKeyName(key)

  def put(self, key: str, value):
    raise FakeUnknownKeyName(key)

  def put_int(self, key: str, value: int):
    raise FakeUnknownKeyName(key)

  def get_param_path(self, key: str = "") -> str:
    return str(self.root / key) if key else str(self.root)


def int_setting(default: int = 0) -> dict:
  return {"min": 0, "max": 60, "default": default}


@pytest.mark.parametrize(("raw", "simple", "soft", "expected", "writes"), [
  (None, False, False, 0, []),
  (None, True, False, 1, [1]),
  (None, False, True, 2, [2]),
  (None, True, True, 2, [2]),
  (b"", True, True, 0, []),
  (b"0", True, True, 0, []),
  (b"1", True, True, 1, []),
  (b"2", False, False, 2, []),
  (b"3", True, True, 0, []),
  (b"02", True, True, 0, []),
  (b"1\n", True, True, 0, []),
  (b"bad", True, True, 0, []),
])
def test_recovery_mode_boot_and_web_agree(tmp_path, raw, simple, soft, expected, writes):
  path = tmp_path / recovery.PARAM
  if raw is not None:
    path.write_bytes(raw)

  class ModeParams:
    values_written = []

    def get_param_path(self, key):
      return str(tmp_path / key)

    def get(self, key):
      assert key == recovery.PARAM
      try:
        return int(path.read_bytes())
      except (FileNotFoundError, ValueError):
        return None

    def get_bool(self, key):
      return {recovery.LEGACY_SIMPLE: simple, recovery.LEGACY_SOFT: soft}[key]

    def put_int(self, key, value):
      assert key == recovery.PARAM
      self.values_written.append(value)
      path.write_text(str(value), encoding="ascii")

  params = ModeParams()
  assert params_service._read_param_value(params, recovery.PARAM, 0) == expected
  recovery.migrate_recovery_mode(params)
  recovery.migrate_recovery_mode(params)
  assert params.values_written == writes
  assert recovery.read_recovery_mode(params) == expected


def test_recovery_mode_web_hot_update_reads_new_key_with_stale_native_registry(tmp_path):
  (tmp_path / recovery.PARAM).write_bytes(b"2")
  assert params_service._read_param_value(StaleParams(tmp_path), recovery.PARAM, 0) == 2


@pytest.mark.parametrize(("saved", "expected"), [
  ({recovery.LEGACY_SIMPLE: "True"}, 1),
  ({recovery.LEGACY_SOFT: False}, 0),
  ({recovery.LEGACY_SIMPLE: 2, recovery.LEGACY_SOFT: [-1]}, 0),
  ({recovery.LEGACY_SIMPLE: 1, recovery.LEGACY_SOFT: "true"}, 2),
  ({recovery.PARAM: 0, recovery.LEGACY_SIMPLE: True, recovery.LEGACY_SOFT: True}, 0),
])
def test_recovery_mode_imports_old_backups_into_single_selection(saved, expected):
  assert params_service._migrate_recovery_backup({**saved, "Unrelated": 9}) == {
    recovery.PARAM: expected, "Unrelated": 9,
  }


@pytest.mark.parametrize("value", [3, -1, 1.9, "02", "2.0", " 2", True, {}, None])
def test_recovery_mode_rejects_malformed_writes_before_storage(monkeypatch, value):
  monkeypatch.setattr(params_service, "HAS_PARAMS", False)
  monkeypatch.setattr(params_service, "_mem_store", {recovery.PARAM: "0"})
  with pytest.raises(ValueError, match="requires 0, 1, or 2"):
    params_service.set_param_value(recovery.PARAM, value)
  assert params_service._mem_store[recovery.PARAM] == "0"


def test_unregistered_json_setting_uses_atomic_file_fallback(tmp_path, monkeypatch):
  stale_params = StaleParams(tmp_path)
  monkeypatch.setattr(params_service, "HAS_PARAMS", True)
  monkeypatch.setattr(params_service, "Params", lambda: stale_params)
  monkeypatch.setattr(params_service, "UnknownKeyName", FakeUnknownKeyName)

  params_service.set_param_value("FutureIntSetting", 42, int_setting())

  assert (tmp_path / "FutureIntSetting").read_text(encoding="utf-8") == "42"
  assert params_service._read_param_value(stale_params, "FutureIntSetting", 0) == 42


def test_dashcam_screen_off_toggle_persists_with_stale_native_registry(tmp_path, monkeypatch):
  key = "Pv5DashcamScreenOff10Min"
  setting = {"min": 0, "max": 1, "default": 0, "control": "toggle"}
  stale_params = StaleParams(tmp_path)
  monkeypatch.setattr(params_service, "HAS_PARAMS", True)
  monkeypatch.setattr(params_service, "Params", lambda: stale_params)
  monkeypatch.setattr(params_service, "UnknownKeyName", FakeUnknownKeyName)

  assert params_service._read_param_value(stale_params, key, setting["default"]) == 0
  for enabled in (True, False):
    params_service.set_param_value(key, enabled, setting)
    assert (tmp_path / key).read_bytes() == (b"1" if enabled else b"0")
    assert params_service._read_param_value(stale_params, key, setting["default"]) == int(enabled)


@pytest.mark.parametrize(("key", "default"), [("Pv5ManualBsdVolume", 50), ("Pv5LaneChangeChimeVolume", 100)])
def test_pv5_chime_volume_settings_keep_native_defaults_and_save_200(monkeypatch, key, default):
  root = Path(__file__).resolve().parents[3]
  catalog = json.loads((root / "carrot_settings.json").read_text(encoding="utf-8"))
  setting = next(item for item in catalog["params"] if item["name"] == key)
  pv5 = next(category for category in catalog["menu"] if category["id"] == "PV5")
  assert any(key in group["params"] for group in pv5["groups"])
  assert (setting["min"], setting["max"], setting["default"]) == (0, 200, default)
  native = (root.parent / "common/params_keys.h").read_text(encoding="utf-8")
  assert f'{{"{key}", {{PERSISTENT, INT, "{default}"}}}}' in native
  saved = {}
  int_type = object()

  class RegisteredParams:
    def get_type(self, name):
      assert name == key
      return int_type

    def get(self, name, *, return_default=False):
      return saved.get(name, default if return_default else None)

    def get_int(self, name):
      return saved.get(name, 0)

    def put_int(self, name, value):
      saved[name] = value

  params = RegisteredParams()
  monkeypatch.setattr(params_service, "HAS_PARAMS", True)
  monkeypatch.setattr(params_service, "Params", lambda: params)
  monkeypatch.setattr(params_service, "ParamKeyType", type("ParamKeyType", (), {"BOOL": object(), "INT": int_type}))

  assert params_service._read_param_value(params, key, 0) == default
  for requested, expected in [(-1, 0), (0, 0), (50, 50), (100, 100), (150, 150), (200, 200), (201, 200)]:
    params_service.set_param_value(key, params_service.clamp_numeric(requested, setting), setting)
    assert params_service._read_param_value(params, key, default) == expected


def test_unregistered_fallback_rejects_names_outside_settings(tmp_path, monkeypatch):
  stale_params = StaleParams(tmp_path)
  monkeypatch.setattr(params_service, "HAS_PARAMS", True)
  monkeypatch.setattr(params_service, "Params", lambda: stale_params)
  monkeypatch.setattr(params_service, "UnknownKeyName", FakeUnknownKeyName)

  with pytest.raises(FakeUnknownKeyName):
    params_service.set_param_value("NotInCarrotSettings", 1)


def test_unregistered_read_fallback_rejects_path_traversal(tmp_path):
  stale_params = StaleParams(tmp_path)
  outside = tmp_path.parent / f"{tmp_path.name}_outside"
  outside.write_text("123", encoding="utf-8")

  try:
    assert params_service._read_param_value(stale_params, f"../{outside.name}", 0) == 0
  finally:
    outside.unlink(missing_ok=True)


def test_unregistered_fallback_does_not_hide_other_write_failures(tmp_path, monkeypatch):
  class BrokenParams(StaleParams):
    def put_int(self, key: str, value: int):
      raise OSError("disk full")

  broken_params = BrokenParams(tmp_path)
  monkeypatch.setattr(params_service, "HAS_PARAMS", True)
  monkeypatch.setattr(params_service, "Params", lambda: broken_params)
  monkeypatch.setattr(params_service, "UnknownKeyName", FakeUnknownKeyName)

  with pytest.raises(OSError, match="disk full"):
    params_service.set_param_value("FutureIntSetting", 1, int_setting())


def test_parked_dashcam_toggle_uses_native_params_and_is_excluded_from_restore(monkeypatch):
  from openpilot.common.pv5_parked_dashcam import PARAM

  class NativeParams:
    def __init__(self):
      self.saved = None
      self.writable = True

    def get(self, key):
      assert key == PARAM
      return self.saved

    def put_bool(self, key, enabled):
      assert key == PARAM
      if self.writable:
        self.saved = enabled

  params = NativeParams()
  monkeypatch.setattr(params_service, "HAS_PARAMS", True)
  monkeypatch.setattr(params_service, "Params", lambda: params)
  monkeypatch.setenv("PV5_PARKED_DASHCAM_TRIAL", "1")
  assert params_service.get_param_value(PARAM, 0) is True
  params_service.set_param_value(PARAM, 0)
  assert params_service.get_param_value(PARAM, 0) is False
  params_service.set_param_value(PARAM, 1)
  assert params_service.get_param_value(PARAM, 0) is True
  assert params_service.filter_param_backup_values({PARAM: True}) == {}

  params.writable = False
  with pytest.raises(OSError, match="could not be saved"):
    params_service.set_param_value(PARAM, 0)


def test_parked_dashcam_toggle_rejects_cross_origin_and_invalid_writes(monkeypatch):
  import asyncio

  from aiohttp import web
  from aiohttp.test_utils import TestClient, TestServer

  from openpilot.common.pv5_parked_dashcam import PARAM
  from openpilot.selfdrive.carrot.server.features import params as feature

  writes = []
  monkeypatch.setattr(feature, "set_param_value", lambda *args: writes.append(args[:2]))
  monkeypatch.setattr(feature, "get_param_values", lambda *args: {PARAM: 0})
  monkeypatch.setattr(feature, "get_settings_cached", lambda: ({}, {}, {PARAM: int_setting()}, []))
  monkeypatch.setattr(feature, "append_param_change", lambda *args, **kwargs: None)
  monkeypatch.setattr(feature, "is_drive_engaged", lambda request: False)

  async def run():
    app = web.Application()
    feature.register(app)
    async with TestClient(TestServer(app)) as client:
      url = "/api/param_set"
      on = {"name": PARAM, "value": 1}
      off = {"name": PARAM, "value": 0}
      assert (await client.post(url, json=on, headers={"Origin": "https://other.test"})).status == 403
      assert (await client.post(url, json=on, headers={"Sec-Fetch-Site": "cross-site"})).status == 403
      assert (await client.post(url, data=json.dumps(on))).status == 415
      assert (await client.post(url, json=on | {"value": "1"})).status == 400
      assert writes == []

      origin = str(client.make_url("/").origin())
      for payload in (on, off):
        response = await client.post(url, json=payload, headers={"Origin": origin})
        assert response.status == 200
        assert (await response.json())["value"] == payload["value"]

  asyncio.run(run())
  assert writes == [(PARAM, 1), (PARAM, 0)]


def test_pv5_rust_toggle_saves_while_engaged_for_next_boot(monkeypatch, tmp_path):
  import asyncio

  from aiohttp import web
  from aiohttp.test_utils import TestClient, TestServer
  from openpilot.common import pv5_rust_status as rust
  from openpilot.selfdrive.carrot.server.features import params as feature

  monkeypatch.setattr(rust, "BOOT_CHOICE", tmp_path / "boot")
  writes = []
  engaged = [True]

  class NativeParams:
    def get_bool(self, key):
      return key == "IsOnroad" or bool(writes and writes[-1][1])

  monkeypatch.setattr(feature, "HAS_PARAMS", True)
  monkeypatch.setattr(params_service, "Params", lambda: NativeParams())
  monkeypatch.setattr(feature, "set_param_value", lambda *args: writes.append(args[:2]))
  monkeypatch.setattr(feature, "get_param_values", lambda *args: {"Pv5RustFast": 0})
  monkeypatch.setattr(feature, "get_settings_cached", lambda: ({}, {}, {"Pv5RustFast": int_setting()}, []))
  monkeypatch.setattr(feature, "append_param_change", lambda *args, **kwargs: None)
  monkeypatch.setattr(feature, "is_drive_engaged", lambda request: engaged[0])

  async def run():
    app = web.Application()
    feature.register(app)
    async with TestClient(TestServer(app)) as client:
      url = "/api/param_set"
      on = {"name": "Pv5RustFast", "value": 1}
      for bad in ("1", 2, -1, 1.0, None):
        assert (await client.post(url, json={**on, "value": bad})).status == 400
      assert (await client.post(url, json=on, headers={"Sec-Fetch-Site": "cross-site"})).status == 403
      assert (await client.post(url, data=json.dumps(on))).status == 415
      assert writes == []
      response = await client.post(url, json=on)
      assert response.status == 200
      assert (await response.json())["value"] == 1
      assert NativeParams().get_bool(rust.PARAM) and not rust.boot_choice(NativeParams())
      engaged[0] = False
      assert (await client.post(url, json={**on, "value": False})).status == 200
      assert not NativeParams().get_bool(rust.PARAM) and not rust.boot_choice(NativeParams())
      monkeypatch.setattr(feature, "HAS_PARAMS", False)
      assert (await client.post(url, json=on)).status == 503

  asyncio.run(run())
  assert writes == [("Pv5RustFast", 1), ("Pv5RustFast", 0)]


def test_park_ssh_toggle_checks_qualification_and_persists_only_explicit_requests(monkeypatch):
  import asyncio

  from aiohttp import web
  from aiohttp.test_utils import TestClient, TestServer

  from openpilot.common import pv5_park_ssh
  from openpilot.selfdrive.carrot.server.features import params as feature

  class NativeParams:
    value = None

    def get(self, name):
      assert name == pv5_park_ssh.PARAM
      return self.value

    def get_type(self, name):
      assert name == pv5_park_ssh.PARAM
      return bool

    def get_bool(self, name):
      return bool(self.get(name))

    def put_bool(self, name, value):
      assert name == pv5_park_ssh.PARAM
      self.value = value

  params = NativeParams()
  ready = [False]
  enrolled = [False]
  monkeypatch.setattr(params_service, "HAS_PARAMS", True)
  monkeypatch.setattr(params_service, "Params", lambda: params)
  monkeypatch.setattr(params_service, "ParamKeyType", type("ParamKeyType", (), {"BOOL": bool}))
  monkeypatch.setattr(pv5_park_ssh, "qualified", lambda: ready[0])
  monkeypatch.setattr(pv5_park_ssh, "registered", lambda: enrolled[0], raising=False)
  monkeypatch.setattr(feature, "get_settings_cached", lambda: ({}, {}, {}, []))
  monkeypatch.setattr(feature, "append_param_change", lambda *args, **kwargs: None)
  monkeypatch.setattr(feature, "observe_param_values", lambda *args, **kwargs: None)
  monkeypatch.setattr(feature, "is_drive_engaged", lambda request: False)

  async def run():
    app = web.Application()
    feature.register(app)
    async with TestClient(TestServer(app)) as client:
      url = "/api/param_set"
      readback = f"/api/params_bulk?names={pv5_park_ssh.PARAM}"
      on = {"name": pv5_park_ssh.PARAM, "value": 1}
      assert (await client.post(url, json=on, headers={"Origin": "https://other.test"})).status == 403
      assert (await client.post(url, json=on | {"value": "1"})).status == 400
      assert (await client.post(url, json=on)).status == 409
      assert params.value is None
      ready[0] = True
      assert (await client.post(url, json=on)).status == 200
      assert params.value is True
      assert params_service.filter_param_backup_values({pv5_park_ssh.PARAM: True}) == {}
      ready[0] = False
      assert (await client.post(url, json=on | {"value": 0})).status == 200
      assert params.value is False

      enrolled[0] = True
      response = await client.post(url, json=on)
      assert response.status == 200
      assert (await response.json())["value"] == 1
      response = await client.get(readback)
      assert response.status == 200
      data = await response.json()
      assert data["ok"] is True
      assert data["values"][pv5_park_ssh.PARAM] is True

      enrolled[0] = False
      assert (await client.post(url, json=on | {"value": 0})).status == 200
      response = await client.get(readback)
      assert response.status == 200
      data = await response.json()
      assert data["ok"] is True
      assert data["values"][pv5_park_ssh.PARAM] is False

  asyncio.run(run())


def test_web_params_cannot_write_internal_driver_monitoring_session_state():
  with pytest.raises(ValueError, match="controlled internally"):
    params_service.set_param_value("DriverMonitoringSessionDisabled", True, {"min": 0, "max": 1, "default": 0})


@pytest.mark.parametrize(
  ("enabled", "is_onroad", "clears_alert"),
  ((False, False, True), (False, True, False), (True, False, False)),
)
def test_driver_monitoring_disable_clears_uncertain_alert_only_offroad(monkeypatch, enabled, is_onroad, clears_alert):
  class FakeParams:
    def __init__(self):
      self.removed = []

    def get_bool(self, key: str) -> bool:
      assert key == "IsOnroad"
      return is_onroad

    def put_bool(self, key: str, value: bool) -> None:
      assert (key, value) == ("DriverMonitoringEnabled", enabled)

    def remove(self, key: str) -> None:
      self.removed.append(key)

  fake_params = FakeParams()
  monkeypatch.setattr(params_service, "HAS_PARAMS", True)
  monkeypatch.setattr(params_service, "Params", lambda: fake_params)
  monkeypatch.setattr(params_service, "ParamKeyType", None)

  params_service.set_param_value(
    "DriverMonitoringEnabled",
    enabled,
    {"min": 0, "max": 1, "default": 1},
  )

  assert fake_params.removed == (["Offroad_DriverMonitoringUncertain"] if clears_alert else [])


def test_failed_driver_monitoring_disable_does_not_clear_uncertain_alert(monkeypatch):
  class BrokenParams:
    removed = []

    def put_bool(self, key: str, value: bool) -> None:
      raise OSError("disk full")

    def remove(self, key: str) -> None:
      self.removed.append(key)

  broken_params = BrokenParams()
  monkeypatch.setattr(params_service, "HAS_PARAMS", True)
  monkeypatch.setattr(params_service, "Params", lambda: broken_params)
  monkeypatch.setattr(params_service, "ParamKeyType", None)

  with pytest.raises(OSError, match="disk full"):
    params_service.set_param_value(
      "DriverMonitoringEnabled",
      False,
      {"min": 0, "max": 1, "default": 1},
    )

  assert broken_params.removed == []


def test_restore_rejects_internal_driver_monitoring_session_state(monkeypatch):
  # The internal-key branch does not need a native Params registry, but the
  # preview API performs its environment check before iterating entries.
  monkeypatch.setattr(params_service, "HAS_PARAMS", True)
  monkeypatch.setattr(params_service, "ParamKeyType", object())
  monkeypatch.setattr(params_service, "Params", object)
  monkeypatch.setattr(params_service, "get_param_values", lambda names, defaults: {})

  preview = params_service.preview_param_restore_values({"DriverMonitoringSessionDisabled": True})
  assert preview["summary"] == {"changed": 0, "same": 0, "skipped": 0, "invalid": 1, "selected": 0}
  assert preview["entries"][0]["reason"] == "controlled internally"
  assert not preview["entries"][0]["apply"]

  restored = params_service.restore_param_values_validated({"DriverMonitoringSessionDisabled": True})
  assert restored["result"] == {"ok_cnt": 0, "fail_cnt": 0, "fails": []}


def test_driver_monitoring_enabled_is_excluded_from_file_and_qr_backups(monkeypatch):
  class FakeParamKeyType:
    BOOL = "bool"
    INT = "int"
    FLOAT = "float"
    TIME = "time"
    STRING = "string"
    JSON = "json"
    BYTES = "bytes"

  class BackupParams:
    def all_keys(self):
      return ["DriverMonitoringEnabled", "DriverMonitoringMode", "CarrotVisionEnabled"]

    def get_type(self, key):
      return FakeParamKeyType.INT if key == "DriverMonitoringMode" else FakeParamKeyType.BOOL

    def get_default_value(self, key):
      return "0" if key == "DriverMonitoringMode" else "1"

    def get(self, key, **_kwargs):
      return {
        "DriverMonitoringEnabled": "0",
        "DriverMonitoringMode": "1",
        "CarrotVisionEnabled": "1",
      }[key]

  monkeypatch.setattr(params_service, "HAS_PARAMS", True)
  monkeypatch.setattr(params_service, "ParamKeyType", FakeParamKeyType)
  monkeypatch.setattr(params_service, "Params", BackupParams)

  assert params_service.get_all_param_values_for_backup() == {
    "DriverMonitoringMode": "1",
    "CarrotVisionEnabled": "1",
  }
  # Keep the existing QR schema so older QR codes still decode the key and the
  # restore filter can safely ignore its value.
  assert params_service._backup_param_names() == [
    "DriverMonitoringEnabled",
    "DriverMonitoringMode",
    "CarrotVisionEnabled",
  ]

  qr = params_service.build_params_qr_payload({
    "DriverMonitoringEnabled": "0",
    "DriverMonitoringSessionDisabled": "1",
    "DriverMonitoringMode": "1",
    "CarrotVisionEnabled": "1",
  })
  assert qr["count"] == 2
  assert params_service.parse_params_qr_payload(qr["payload"]) == {
    "DriverMonitoringMode": "1",
    "CarrotVisionEnabled": "1",
  }

  # Simulate a QR made before the exclusion policy. The stable schema still
  # decodes the key, but restore refuses to apply it even when selected.
  old_qr = params_service._build_params_qr_payload_v4({
    "DriverMonitoringEnabled": "0",
    "DriverMonitoringMode": "1",
  })
  old_values = params_service.parse_params_qr_payload(old_qr["payload"])
  assert old_values == {
    "DriverMonitoringEnabled": "0",
    "DriverMonitoringMode": "1",
  }
  monkeypatch.setattr(params_service, "get_param_values", lambda names, defaults: {
    "DriverMonitoringEnabled": True,
    "DriverMonitoringMode": 0,
  })
  restored = params_service.restore_param_values_validated(
    old_values,
    selected_keys=["DriverMonitoringEnabled"],
  )
  entries = {entry["key"]: entry for entry in restored["preview"]["entries"]}
  assert entries["DriverMonitoringEnabled"]["reason"] == "excluded from backup restore"
  assert not entries["DriverMonitoringEnabled"]["apply"]
  assert restored["result"] == {"ok_cnt": 0, "fail_cnt": 0, "fails": []}


def test_driver_monitoring_enabled_from_old_backup_is_not_restored(monkeypatch):
  monkeypatch.setattr(params_service, "HAS_PARAMS", True)
  monkeypatch.setattr(params_service, "ParamKeyType", object())
  monkeypatch.setattr(params_service, "Params", object)
  monkeypatch.setattr(params_service, "get_param_values", lambda names, defaults: {})

  preview = params_service.preview_param_restore_values(
    {"DriverMonitoringEnabled": "0"},
    selected_keys=["DriverMonitoringEnabled"],
  )
  assert preview["summary"] == {"changed": 0, "same": 0, "skipped": 1, "invalid": 0, "selected": 0}
  assert preview["entries"][0]["reason"] == "excluded from backup restore"
  assert not preview["entries"][0]["apply"]

  restored = params_service.restore_param_values_from_backup({"DriverMonitoringEnabled": "0"})
  assert restored == {"ok_cnt": 0, "fail_cnt": 0, "fails": []}


def test_reset_defaults_restores_driver_monitoring_enabled_to_on(monkeypatch):
  class FakeParamKeyType:
    BOOL = "bool"
    INT = "int"
    FLOAT = "float"
    TIME = "time"
    STRING = "string"
    JSON = "json"
    BYTES = "bytes"

  class RestoreParams:
    def get_type(self, key):
      assert key == "DriverMonitoringEnabled"
      return FakeParamKeyType.BOOL

    def get_bool(self, key):
      assert key == "DriverMonitoringEnabled"
      return False

  writes = []
  monkeypatch.setattr(params_service, "HAS_PARAMS", True)
  monkeypatch.setattr(params_service, "ParamKeyType", FakeParamKeyType)
  monkeypatch.setattr(params_service, "Params", RestoreParams)
  monkeypatch.setattr(params_service, "_catalog_definitions", dict)
  monkeypatch.setattr(params_service, "get_param_values", lambda names, defaults: {"DriverMonitoringEnabled": False})
  monkeypatch.setattr(params_service, "set_param_value", lambda key, value, definition=None: writes.append((key, value)))

  restored = params_service.restore_param_values_validated(
    {"DriverMonitoringEnabled": "1"},
    source="reset_defaults",
  )

  assert restored["preview"]["summary"] == {
    "changed": 1,
    "same": 0,
    "skipped": 0,
    "invalid": 0,
    "selected": 1,
  }
  assert restored["preview"]["entries"][0]["value"] is True
  assert restored["result"] == {"ok_cnt": 1, "fail_cnt": 0, "fails": []}
  assert writes == [("DriverMonitoringEnabled", True)]


def test_reset_defaults_restores_native_sound_volumes(monkeypatch):
  import asyncio
  from enum import Enum

  from openpilot.selfdrive.carrot.server.features import system
  from openpilot.selfdrive.carrot.server.services import param_changes, settings

  defaults = {"SoundVolumeAdjust": 100, "SoundVolumeAdjustEngage": 10}
  root = Path(__file__).resolve().parents[3]
  catalog = json.loads((root / "carrot_settings.json").read_text(encoding="utf-8"))
  by_name = {item["name"]: item for item in catalog["params"] if item["name"] in defaults}
  native = (root.parent / "common/params_keys.h").read_text(encoding="utf-8")
  for key, default in defaults.items():
    assert f'{{"{key}", {{PERSISTENT, INT, "{default}"}}}}' in native

  class FakeParamKeyType(Enum):
    BOOL = "bool"
    INT = "int"
    FLOAT = "float"
    TIME = "time"
    STRING = "string"
    JSON = "json"
    BYTES = "bytes"

  saved = {"SoundVolumeAdjust": 70, "SoundVolumeAdjustEngage": 35}

  class RestoreParams:
    def get_type(self, key):
      assert key in defaults
      return FakeParamKeyType.INT

    def get_int(self, key):
      return saved[key]

    def put_int(self, key, value):
      saved[key] = value

  def get_sound_settings():
    return catalog, {}, by_name, []

  monkeypatch.setattr(system, "HAS_PARAMS", True)
  monkeypatch.setattr(system, "get_settings_cached", get_sound_settings)
  monkeypatch.setattr(settings, "get_settings_cached", get_sound_settings)
  monkeypatch.setattr(params_service, "HAS_PARAMS", True)
  monkeypatch.setattr(params_service, "ParamKeyType", FakeParamKeyType)
  monkeypatch.setattr(params_service, "Params", RestoreParams)
  monkeypatch.setattr(param_changes, "append_param_change", lambda *args, **kwargs: None)

  response = asyncio.run(system.api_set_default(None))
  assert response.status == 200
  result = json.loads(response.text)
  assert result["values"] == defaults
  assert result["result"] == {"ok_cnt": 2, "fail_cnt": 0, "fails": []}
  assert params_service.get_param_values(list(defaults)) == defaults


def test_old_params_backup_file_is_filtered_before_download(tmp_path):
  backup_path = tmp_path / "params_backup.json"
  backup_path.write_text(json.dumps({
    "DriverMonitoringEnabled": "0",
    "DriverMonitoringSessionDisabled": "1",
    "DriverMonitoringMode": "1",
  }), encoding="utf-8")
  assert params_service.read_param_backup_values(str(backup_path)) == {"DriverMonitoringMode": "1"}


def test_map_param_reader_reads_map_fps_file_while_native_registry_is_stale(tmp_path):
  stale_params = StaleParams(tmp_path)
  (tmp_path / "ClusterNaviMapFps").write_text("3", encoding="utf-8")

  reader = carrot_navi.ClusterNaviMapParamReader(stale_params)

  assert reader._read_int("ClusterNaviMapFps", 1) == 3
