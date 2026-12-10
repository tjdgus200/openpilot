import asyncio
import json
from enum import Enum
from types import SimpleNamespace

import pytest

from openpilot.selfdrive.carrot.server.features import params as params_api
from openpilot.selfdrive.carrot.server.services import param_changes, setting_profiles
from openpilot.selfdrive.carrot.server.services import params as params_service


LANE = "Pv5LaneChangeChimeVolume"
BSD = "Pv5ManualBsdVolume"
OTHER = "DriverMonitoringMode"
DEFAULTS = {LANE: 100, BSD: 50, OTHER: 0}
INITIAL = {LANE: 125, BSD: 75, OTHER: 0}


@pytest.fixture
def stored(monkeypatch):
  types = Enum("ParamKeyType", "BOOL INT FLOAT TIME STRING JSON BYTES")
  values = INITIAL.copy()

  class MemoryParams:
    def all_keys(self):
      return list(DEFAULTS)

    def get_type(self, key):
      assert key in DEFAULTS
      return types.INT

    def get_default_value(self, key):
      return DEFAULTS[key]

    def get(self, key, *, return_default=False, block=False):
      return values.get(key, DEFAULTS[key] if return_default else None)

    def get_int(self, key):
      return values.get(key, 0)

    def put_int(self, key, value):
      values[key] = value

  for module in (params_api, params_service):
    monkeypatch.setattr(module, "HAS_PARAMS", True)
    monkeypatch.setattr(module, "ParamKeyType", types)
  monkeypatch.setattr(params_service, "Params", MemoryParams)
  monkeypatch.setattr(param_changes, "append_param_change", lambda *args, **kwargs: None)
  return values


@pytest.mark.parametrize("bad_key, muted_key", [(LANE, BSD), (BSD, LANE)])
@pytest.mark.parametrize("bad_value", [-1, 201, -0.1, "200.00000000000000001", "1.5", True, None, [], "oops", float("inf")])
def test_chime_restore_preview_rejects_invalid_and_applies_other_fields(stored, bad_key, muted_key, bad_value):
  values = {bad_key: bad_value, muted_key: "0", OTHER: 1}
  restored = params_service.restore_param_values_validated(values)
  entries = {entry["key"]: entry for entry in restored["preview"]["entries"]}
  assert entries[bad_key]["status"] == "invalid"
  assert "0 to 200" in entries[bad_key]["reason"]
  assert not entries[bad_key]["apply"]
  assert entries[muted_key]["value"] == 0
  assert entries[muted_key]["apply"]
  assert restored["result"] == {"ok_cnt": 2, "fail_cnt": 0, "fails": []}
  assert stored == {bad_key: INITIAL[bad_key], muted_key: 0, OTHER: 1}
  json.dumps(restored, allow_nan=False)


@pytest.mark.parametrize("version, bad_value", [(2, -1), (4, "200.00000000000000001"), (4, True)])
@pytest.mark.parametrize("selective", [False, True])
def test_chime_qr_restore_rejects_invalid_values(stored, version, bad_value, selective):
  values = {LANE: bad_value, BSD: "200.0", OTHER: "1"}
  build = params_service._build_params_qr_payload_v2 if version == 2 else params_service._build_params_qr_payload_v4
  payload = build(values)["payload"]
  body = {"payload": payload}
  if selective:
    body["keys"] = [LANE, BSD]

  async def request_json():
    return body

  request = SimpleNamespace(json=request_json)
  preview_response = asyncio.run(params_api.api_params_restore_preview(request))
  apply_response = asyncio.run(params_api.api_params_restore_json(request))
  assert preview_response.status == apply_response.status == 200
  preview = json.loads(preview_response.text)["preview"]
  applied = json.loads(apply_response.text)
  assert preview == applied["preview"]
  assert preview["summary"]["invalid"] == 1
  assert applied["result"]["ok_cnt"] == (1 if selective else 2)
  assert stored == {LANE: INITIAL[LANE], BSD: 200, OTHER: int(not selective)}


@pytest.mark.parametrize("selective", [False, True])
def test_chime_profile_restore_preserves_invalid_and_omitted_values(stored, monkeypatch, selective):
  old_values = {OTHER: 1}
  profiles = {"old": {"values": old_values}, "mixed": {"values": {BSD: -1, LANE: 0, OTHER: 2}}}
  monkeypatch.setattr(setting_profiles, "get_setting_profile", profiles.get)
  monkeypatch.setattr(setting_profiles, "get_settings_cached", lambda: (None, None, {key: {} for key in DEFAULTS}, None))

  assert setting_profiles.apply_setting_profile("old")["result"]["ok_cnt"] == 1
  assert stored == {**INITIAL, OTHER: 1}
  selected_values = {BSD: -1, LANE: 0} if selective else None
  assert setting_profiles.preview_setting_profile("mixed", selected_values)["summary"]["invalid"] == 1
  assert setting_profiles.apply_setting_profile("mixed", selected_values)["result"]["ok_cnt"] == (1 if selective else 2)
  assert stored == {LANE: 0, BSD: INITIAL[BSD], OTHER: 1 if selective else 2}


def test_chime_explicit_mute_applies_before_native_key_table_reload(stored, tmp_path, monkeypatch):
  class UnknownKey(Exception):
    pass

  class StaleParams:
    def get_type(self, key):
      raise UnknownKey(key)

    def get(self, key):
      raise UnknownKey(key)

    def put_int(self, key, value):
      raise UnknownKey(key)

    def get_param_path(self, key=""):
      return str(param_dir / key)

  param_dir = tmp_path / "d"
  param_dir.mkdir()
  monkeypatch.setattr(params_service, "Params", StaleParams)
  monkeypatch.setattr(params_service, "UnknownKeyName", UnknownKey)
  monkeypatch.setattr(params_service, "_catalog_definitions", lambda: {
    key: {"min": 0, "max": 200, "default": DEFAULTS[key]} for key in (LANE, BSD)
  })
  restored = params_service.restore_param_values_validated({LANE: "0"})
  assert restored["preview"]["entries"][0]["current"] == DEFAULTS[LANE]
  assert restored["result"]["ok_cnt"] == 1
  assert (param_dir / LANE).read_bytes() == b"0"


def test_chime_multipart_restore_rejects_invalid_volume_and_retains_others(stored):
  backup = json.dumps({LANE: -0.01, BSD: "0", OTHER: "1"}).encode("utf-8")

  async def read(*, decode):
    assert not decode
    return backup

  async def next_part():
    return SimpleNamespace(name="file", read=read)

  async def multipart():
    return SimpleNamespace(next=next_part)

  request = SimpleNamespace(multipart=multipart)
  response = asyncio.run(params_api.api_params_restore(request))
  assert response.status == 200
  result = json.loads(response.text)["result"]
  assert result["ok_cnt"] == 2
  assert result["fail_cnt"] == 1
  assert result["fails"][0]["key"] == LANE
  assert stored == {LANE: INITIAL[LANE], BSD: 0, OTHER: 1}
