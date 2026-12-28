"""Guards the fields the settings UI now reads straight from the catalogue.

Display units and control kinds used to live in hardcoded tables inside
web/js/pages/setting.js, so adding a parameter meant editing two places and
forgetting one was silent. They are declared per parameter now; these tests
keep the declarations well formed.
"""
import json
from pathlib import Path

import pytest

from openpilot.selfdrive.carrot.server.services.settings import (
  build_menu_categories,
  current_vehicle_brand,
  filter_settings_catalog_for_brand,
  group_index,
  with_vehicle_gap_limits,
  with_vehicle_lateral_mode,
  with_vehicle_longitudinal_mode,
)

SETTINGS_PATH = Path(__file__).resolve().parents[3] / "carrot_settings.json"
PARAMS_KEYS_PATH = Path(__file__).resolve().parents[4] / "common" / "params_keys.h"

# Mirrors SETTING_DISPLAY_UNIT_TYPES / SETTING_CONTROL_KINDS in setting.js.
KNOWN_DISPLAY_UNITS = {"raw", "speedKph", "speedSelected", "distanceCm", "distanceM", "timeSec", "timeMs", "timeMin", "percent", "degree"}
KNOWN_CONTROL_KINDS = {"toggle", "segmented", "select", "slider"}
KNOWN_RISK_LEVELS = {"high", "medium"}


@pytest.fixture(scope="module")
def settings():
  with SETTINGS_PATH.open(encoding="utf-8") as f:
    return json.load(f)


@pytest.fixture(scope="module")
def params(settings):
  return settings["params"]


def test_the_catalogue_is_readable_and_populated(params):
  assert len(params) > 100
  assert all(isinstance(p.get("name"), str) and p["name"] for p in params)


def test_localized_setting_summaries_and_related_controls(params):
  by_name = {p["name"]: p for p in params}
  for name, item in by_name.items():
    for key in ("descr", "edescr", "cdescr"):
      assert item[key].strip(), (name, key)
    assert not any(word in item["descr"] for word in ("니다.", "세요.")), name
    related = item.get("related", [])
    assert isinstance(related, list) and len(related) == len(set(related)), name
    assert all(target in by_name and target != name for target in related), name

  atc = by_name["AutoTurnControl"]
  distance = by_name["AutoTurnControlRightLaneChange"]
  for key in ("descr", "edescr", "cdescr"):
    assert [line.split(": ", 1)[0] for line in atc[key].splitlines()] == ["0", "1", "2", "3"]
    assert all(value in distance[key] for value in ("500", "30"))
  assert distance["name"] in atc["related"]
  assert {"AutoBlinkerControl", "LaneChangeNeedTorque"} <= set(distance["related"])
  assert all(term in distance["descr"] for term in ("0m", "500m", "30km/h", "안전 조건"))
  manual = by_name["ManualLaneChangeIndicator"]
  for key, side in (("descr", "우측"), ("edescr", "Right"), ("cdescr", "右侧")):
    assert side in manual[key] and "2.5" in manual[key]
  assert "AutoBlinkerControl" in manual["related"]


def test_model_v_signal_trial_is_an_opt_in_speed_switch(settings):
  from openpilot.selfdrive.carrot.server.services.params import filter_param_backup_values
  _, by_name, _ = group_index(settings)
  driving = next(c for c in build_menu_categories(settings, by_name) if c["id"] == "DRIVING")
  speed = next(g for g in driving["groups"] if g["id"] == "SPEED")
  traffic = next(s for s in speed["sections"] if s["id"] == "SPEED_TRAFFIC")
  name = "ModelVSignalDecel"
  item = by_name[name]
  assert (item["control"], item["default"], item["risk"]) == ("toggle", 0, "high")
  assert item["related"] == ["SignalAssistMode", "TrafficLightDetectMode"]
  assert {name, *item["related"]} <= set(traffic["items"])
  for prefix, warning, saved in (("", "폐쇄 코스", "직접 끌 때까지"), ("e", "Closed courses", "until switched off"), ("c", "封闭场地", "手动关闭")):
    assert item[prefix + "title"] and all(s in item[prefix + "descr"] for s in (warning, saved, "openpilot", "2", "3"))
  assert '{"ModelVSignalDecel", {PERSISTENT, BOOL, "0"}}' in PARAMS_KEYS_PATH.read_text(encoding="utf-8")
  assert name not in filter_param_backup_values({name: 1})


def test_tesla_switches_have_a_dedicated_browser_group(settings):
  _, by_name, _ = group_index(settings)
  categories = build_menu_categories(settings, by_name)
  driving = next(category for category in categories if category["id"] == "DRIVING")
  tesla = next(group for group in driving["groups"] if group["id"] == "TESLA")
  expected = ["TeslaAutoTurnSignals", "TeslaCanTrafficStop", "TeslaManualLaneSignals",
              "TeslaModelDesireSignals", "TeslaModelPathSignals", "TeslaAutoSpeedLimit"]
  assert tesla["count"] == 6
  assert tesla["sections"][0]["items"] == expected
  for category in categories:
    for group in category["groups"]:
      if group["id"] != "TESLA":
        assert not set(expected).intersection(name for section in group["sections"] for name in section["items"])
  wheel = by_name["TeslaAutoSpeedLimit"]
  assert (wheel["control"], wheel["default"], wheel["min"], wheel["max"]) == ("toggle", 0, 0, 1)
  assert '{"TeslaAutoSpeedLimit", {PERSISTENT, BOOL, "0"}}' in PARAMS_KEYS_PATH.read_text(encoding="utf-8")


@pytest.mark.parametrize("maximum", (3, 4))
def test_gap_cycle_catalog_uses_vehicle_maximum_without_mutating_cache(settings, maximum):
  groups, by_name, groups_list = group_index(settings)
  original = by_name["CruiseGapLevels"]
  data, adapted_groups, adapted_names, _ = with_vehicle_gap_limits((settings, groups, by_name, groups_list), maximum)
  selected = adapted_names["CruiseGapLevels"]
  assert (selected["min"], selected["max"], selected["default"]) == (2, maximum, maximum)
  assert all(len(options) == maximum - 1 for options in selected["options"].values())
  from openpilot.selfdrive.carrot.server.services.params import clamp_numeric
  assert clamp_numeric(4, selected) == maximum
  assert clamp_numeric(1, selected) == 2
  assert next(p for p in data["params"] if p["name"] == "CruiseGapLevels") is selected
  assert next(p for p in adapted_groups[selected["group"]] if p["name"] == "CruiseGapLevels") is selected
  assert (original["max"], original["default"]) == (4, 4)
  assert all(len(options) == 3 for options in original["options"].values())


@pytest.mark.parametrize("maximum,stored,expected", ((3, 4, 3), (4, 4, 4), (3, 2, 2), (4, 3, 3), (3, 0, 3)))
def test_gap_cycle_read_matches_vehicle_limit(monkeypatch, maximum, stored, expected):
  from openpilot.selfdrive.carrot.server.services import params as service
  class FakeParams:
    def get_int(self, key):
      return maximum
  monkeypatch.setattr(service, "HAS_PARAMS", True)
  monkeypatch.setattr(service, "Params", FakeParams)
  monkeypatch.setattr(service, "_read_param_value", lambda params, name, default: stored)
  assert service.get_param_values(["CruiseGapLevels"], {"CruiseGapLevels": maximum}) == {"CruiseGapLevels": expected}


def test_gap_cycle_setting_is_registered_and_in_gap_menu(settings):
  assert '{"CruiseGapLevels", {PERSISTENT, INT, "4"}}' in PARAMS_KEYS_PATH.read_text(encoding="utf-8")
  groups, by_name, _ = group_index(settings)
  categories = build_menu_categories(settings, by_name)
  section = next(section for category in categories for group in category["groups"] for section in group["sections"]
                 if "TFollowGap1" in section["items"])
  assert section["items"].index("CruiseGapLevels") < section["items"].index("TFollowGap1")


def test_rear_camera_hold_uses_meter_values_and_persistent_default(settings, params):
  hold = next(p for p in params if p["name"] == "AutoNaviRearCameraHoldDistance")
  assert (hold["min"], hold["max"], hold["default"], hold["unit"]) == (0, 300, 100, 10)
  assert '"AutoNaviRearCameraHoldDistance", {PERSISTENT, INT, "100"}' in PARAMS_KEYS_PATH.read_text(encoding="utf-8")
  driving = next(category for category in settings["menu"] if category["id"] == "DRIVING")
  speed = next(group for group in driving["groups"] if group["id"] == "SPEED")
  cameras = next(group for group in speed["groups"] if group["id"] == "SPEED_CAMERA")
  assert hold["name"] in cameras["params"]


def test_onnx_vision_toggle_uses_existing_runtime_flag_and_first_steering_section(settings, params):
  by_name = {p["name"]: p for p in params}
  vision = by_name["ShareData"]
  assert (vision["control"], vision["min"], vision["max"], vision["default"]) == ("toggle", 0, 1, 0)
  assert vision["risk"] == "high"
  assert '{"ShareData", {PERSISTENT, INT, "0"}}' in PARAMS_KEYS_PATH.read_text(encoding="utf-8")
  driving = next(category for category in settings["menu"] if category["id"] == "DRIVING")
  steering = next(group for group in driving["groups"] if group["id"] == "STEER")
  onnx = steering["groups"][0]
  lane_change = next(group for group in steering["groups"] if group["id"] == "STEER_LANECHANGE")
  assert onnx["id"] == "STEER_ONNX"
  detail_names = [
    "OnnxBsdEnabled",
    "OnnxLaneThreshold", "OnnxLaneIntervalMs", "OnnxBsdThreshold",
    "OnnxBsdSmoothingMs", "OnnxBsdIntervalMs",
  ]
  assert onnx["params"] == ["ShareData", *detail_names]
  assert "ShareData" not in lane_change["params"]
  for name in detail_names:
    assert by_name[name]["detail_parent"] == "ShareData"
    assert by_name[name]["detail_section"] in ("lane", "bsd")
    assert f'{{"{name}", {{PERSISTENT, INT,' in PARAMS_KEYS_PATH.read_text(encoding="utf-8")
  bsd_enabled = by_name["OnnxBsdEnabled"]
  assert (bsd_enabled["control"], bsd_enabled["min"], bsd_enabled["max"], bsd_enabled["default"]) == ("toggle", 0, 1, 0)
  for title in ("title", "etitle", "ctitle"):
    assert "ONNX" in vision[title]


def test_pv5_radar_dec_is_default_off_under_longitudinal_assist(settings, params):
  item = next(p for p in params if p["name"] == "Pv5RadarDec")
  assert (item["control"], item["risk"], item["min"], item["max"], item["default"]) == ("toggle", "high", 0, 1, 0)
  for field in ("descr", "edescr", "cdescr"):
    assert item[field].strip()
  assert "실험 모드도 켜야" in item["descr"]
  assert "급끼어들기에서 제동을 보장하지" in item["descr"]
  assert '{"Pv5RadarDec", {PERSISTENT, BOOL, "0"}}' in PARAMS_KEYS_PATH.read_text(encoding="utf-8")
  assist = next(group for category in settings["menu"] if category["id"] == "PV5"
                for group in category["groups"] if group["id"] == "PV5_ASSIST")
  names = assist["params"]
  start = names.index("Pv5CutInAccelHold") + 1
  assert names[start:start + 3] == ["Pv5LongitudinalAssist", "Pv5RadarDec", "Pv5ModelRadarAssist"]


def test_obsolete_lead_response_settings_are_removed(settings, params):
  removed = {"JLeadFactor3", "RadarReactionFactor"}
  by_name = {p["name"] for p in params}
  assert removed.isdisjoint(by_name)
  assert all(
    removed.isdisjoint(group.get("params", []))
    for category in settings["menu"]
    for section in category.get("groups", [])
    for group in section.get("groups", [])
  )
  params_keys = PARAMS_KEYS_PATH.read_text(encoding="utf-8")
  assert all(name not in params_keys for name in removed)


def test_automatic_driving_mode_exposes_manual_normal_and_eco_choices(params):
  by_name = {p["name"]: p for p in params}
  automatic = by_name["MyDrivingModeAuto"]
  assert (automatic["min"], automatic["max"], automatic["default"]) == (0, 2, 0)
  assert "1:일반↔안전" in automatic["descr"]
  assert "2:에코↔안전" in automatic["descr"]


def test_longitudinal_comfort_settings_use_driver_facing_language(params):
  by_name = {p["name"]: p for p in params}

  assert "DynamicTFollow" not in by_name

  lead_accel_response = by_name["LeadAccelResponse"]
  assert (lead_accel_response["min"], lead_accel_response["max"], lead_accel_response["default"]) == (0, 5, 0)
  assert lead_accel_response["control"] == "select"
  assert all(lead_accel_response[key].strip() for key in ("descr", "edescr", "cdescr"))
  assert lead_accel_response["options"]["ko"][3] == "3 균형 추종"
  assert lead_accel_response["options"]["ko"][-1] == "5 최대 추종(시험)"

  params_keys = PARAMS_KEYS_PATH.read_text(encoding="utf-8")
  assert '{"LeadAccelResponse", {PERSISTENT, INT, "0"}}' in params_keys
  assert '{"DynamicTFollow",' not in params_keys

  lane_change = by_name["DynamicTFollowLC"]
  assert lane_change["default"] == 100
  assert "100은 추가 완화 없음" in lane_change["descr"]

  driving_mode = by_name["MyDrivingMode"]
  assert "ComfortBrake" not in driving_mode["descr"]
  assert "멀리서부터 천천히 감속" in driving_mode["descr"]


def test_deceleration_gap_margin_defaults_match_registry(params):
  decel_margin = next(p for p in params if p["name"] == "TFollowDecelBoost")
  assert decel_margin["default"] == 0
  assert "목표 간격" in decel_margin["descr"]
  params_keys = PARAMS_KEYS_PATH.read_text(encoding="utf-8")
  assert '{"TFollowDecelBoost", {PERSISTENT, INT, "0"}}' in params_keys


def test_longitudinal_pid_defaults_match_registry(params):
  by_name = {p["name"]: p for p in params}
  assert tuple(by_name[name]["default"] for name in (
    "LongTuningKpV", "LongTuningKiV", "LongTuningKf",
  )) == (100, 0, 100)
  for name in ("LongTuningKpV", "LongTuningKiV", "LongTuningKf"):
    assert by_name[name]["hidden_brands"] == ["hyundai", "toyota"]
    assert "Toyota/Lexus" in by_name[name]["edescr"]
    assert "현대·기아·제네시스" in by_name[name]["descr"]
    assert "hidden and ignored" in by_name[name]["edescr"]

  params_keys = PARAMS_KEYS_PATH.read_text(encoding="utf-8")
  for name, default in (
    ("LongTuningKpV", 100),
    ("LongTuningKiV", 0),
    ("LongTuningKf", 100),
  ):
    assert f'{{"{name}", {{PERSISTENT, INT, "{default}"}}}}' in params_keys


@pytest.mark.parametrize("brand", ["hyundai", "toyota"])
def test_fixed_tuning_catalog_hides_longitudinal_pid_settings(settings, brand):
  groups, by_name, groups_list = group_index(settings)
  categories = build_menu_categories(settings, by_name)
  hidden = {"LongTuningKpV", "LongTuningKiV", "LongTuningKf"}

  filtered_groups, filtered_groups_list, filtered_categories, hidden_names = filter_settings_catalog_for_brand(
    groups, groups_list, categories, brand,
  )
  visible_names = {item["name"] for items in filtered_groups.values() for item in items}
  menu_names = {
    name
    for category in filtered_categories
    for group in category["groups"]
    for section in group["sections"]
    for name in section["items"]
  }

  assert hidden_names == hidden | {"Pv5ArHighQuality", "Pv5ArWideCamera", "Pv5JetlinkTransport"}
  assert hidden_names.isdisjoint(visible_names)
  assert hidden_names.isdisjoint(menu_names)
  assert all(
    group["count"] == sum(1 for item in filtered_groups[group["group"]]
                          if not item.get("detail_parent") and not item.get("search_only"))
    for group in filtered_groups_list
  )


def test_other_brands_keep_longitudinal_pid_settings(settings):
  groups, by_name, groups_list = group_index(settings)
  categories = build_menu_categories(settings, by_name)
  filtered_groups, _filtered_groups_list, _filtered_categories, hidden_names = filter_settings_catalog_for_brand(
    groups, groups_list, categories, "gm",
  )
  visible_names = {item["name"] for items in filtered_groups.values() for item in items}

  assert hidden_names == {"Pv5ArHighQuality", "Pv5ArWideCamera", "Pv5JetlinkTransport"}
  assert hidden_names.isdisjoint(visible_names)
  assert {"LongTuningKpV", "LongTuningKiV", "LongTuningKf"} <= visible_names


@pytest.mark.parametrize("car_name", [
  b"HYUNDAI_IONIQ_5_PE",
  "KIA_EV6",
  "GENESIS_G80_2ND_GEN_FL",
])
def test_vehicle_brand_falls_back_to_hkg_car_name(car_name):
  class FakeParams:
    def get(self, name):
      return {"CarParamsPersistent": None, "CarName": car_name}.get(name)

  assert current_vehicle_brand(FakeParams()) == "hyundai"


def test_vehicle_brand_does_not_hide_settings_for_other_car_name():
  class FakeParams:
    def get(self, name):
      return {"CarParamsPersistent": None, "CarName": "TOYOTA_RAV4"}.get(name)

  assert current_vehicle_brand(FakeParams()) == ""


def test_c3x_lite_hardware_setting_is_exposed(settings, params):
  by_name = {p["name"]: p for p in params}
  c3x_lite = by_name["HardwareC3xLite"]
  assert (c3x_lite["min"], c3x_lite["max"], c3x_lite["default"]) == (0, 1, 0)
  assert c3x_lite["control"] == "toggle"
  assert c3x_lite["risk"] == "high"

  vehicle = next(category for category in settings["menu"] if category["id"] == "VEHICLE")
  device_hardware = next(group for group in vehicle["groups"] if group["id"] == "VEH_DEVICE")
  assert device_hardware["params"] == ["CommaPedalEnabled", "HardwareC3xLite"]


def test_comma_pedal_toggle_is_default_off_and_under_device_hardware(settings, params):
  by_name = {p["name"]: p for p in params}
  pedal = by_name["CommaPedalEnabled"]
  assert pedal["title"] == "Comma Pedal사용"
  assert pedal["descr"].startswith("ACC 미장착 차량(CC_ONLY_CAR)에서 Comma Pedal로 가감속을 제어함.")
  for key in ("descr", "edescr", "cdescr"):
    assert "CC_ONLY_CAR" in pedal[key] and "Cruise ready" in pedal[key]
    assert "HardwareC3xLite" not in pedal[key]
  assert "순정 크루즈 컨트롤이 우선" in pedal["descr"]
  assert (pedal["min"], pedal["max"], pedal["default"]) == (0, 1, 0)
  assert pedal["control"] == "toggle"
  assert pedal["risk"] == "high"
  params_keys = PARAMS_KEYS_PATH.read_text(encoding="utf-8")
  assert '{"CommaPedalEnabled", {PERSISTENT, INT, "0"}}' in params_keys
  vehicle = next(category for category in settings["menu"] if category["id"] == "VEHICLE")
  device_hardware = next(group for group in vehicle["groups"] if group["id"] == "VEH_DEVICE")
  assert pedal["name"] in device_hardware["params"]


def test_wide_camera_fallback_setting_is_exposed(settings, params):
  by_name = {p["name"]: p for p in params}
  use_wide_camera = by_name["UseWideCamera"]
  assert (use_wide_camera["min"], use_wide_camera["max"], use_wide_camera["default"]) == (0, 1, 1)
  assert use_wide_camera["control"] == "toggle"
  assert use_wide_camera["risk"] == "high"
  assert "재부팅" in use_wide_camera["descr"]
  assert "Reboot" in use_wide_camera["edescr"]

  system = next(category for category in settings["menu"] if category["id"] == "SYSTEM")
  camera = next(group for group in system["groups"] if group["id"] == "SYS_CAMERA")
  assert camera["params"][0] == "UseWideCamera"

  params_keys = PARAMS_KEYS_PATH.read_text(encoding="utf-8")
  assert '{"UseWideCamera", {PERSISTENT, BOOL, "1"}}' in params_keys


def test_comma_driving_view_exposes_only_selectable_layouts_in_pv5_menu(settings):
  name = "Pv5CommaDrivingView"
  _, by_name, _ = group_index(settings)
  item = by_name[name]
  assert (item["control"], item["min"], item["max"], item["unit"], item["default"]) == ("segmented", 0, 5, 1, 0)
  assert item["options"]["ko"] == ["카메라", "HUD 도로", "네이버 지도", "카메라+레이더", "일반각+광각", "정보 바만"]
  assert all(len(item["options"][locale]) == 6 for locale in ("ko", "en", "zh"))
  categories = build_menu_categories(settings, by_name)
  locations = [(category["id"], group["id"]) for category in categories for group in category["groups"]
               for section in group["sections"] if name in section["items"]]
  assert locations == [("PV5", "PV5_COMMA_DISPLAY")]


def test_parked_dashcam_trial_uses_default_off_toggle_in_pv5_menu(settings):
  from openpilot.common.pv5_parked_dashcam import PARAM

  _, by_name, _ = group_index(settings)
  assert by_name[PARAM]["control"] == "toggle"
  assert by_name[PARAM]["default"] == 0
  categories = build_menu_categories(settings, by_name)
  pv5 = next(category for category in categories if category["id"] == "PV5")
  dashcam = next(group for group in pv5["groups"] if group["id"] == "PV5_PARKED_DASHCAM")
  assert any(PARAM in section["items"] for section in dashcam["sections"])
  screen_off = "Pv5DashcamScreenOff10Min"
  item = by_name[screen_off]
  assert (item["control"], item["min"], item["max"], item["default"], item["unit"]) == ("toggle", 0, 1, 0, 1)
  items = [name for section in dashcam["sections"] for name in section["items"]]
  assert items[:2] == [PARAM, screen_off]
  assert all("10" in item[field] for field in ("title", "etitle", "ctitle"))
  assert f'{{"{screen_off}", {{PERSISTENT, BOOL, "0"}}}}' in PARAMS_KEYS_PATH.read_text(encoding="utf-8")
  standby = "Pv5ParkTelemetryOnly10Min"
  assert items.count(standby) == 1
  assert (by_name[standby]["control"], by_name[standby]["default"]) == ("toggle", 0)
  for prefix, duration in (("", "10분"), ("e", "10 minutes"), ("c", "10 分钟")):
    for name, key in ((standby, "title"), (standby, "descr"), (PARAM, "descr")):
      assert duration in by_name[name][prefix + key].lower()
  assert "녹화를 멈춤" in by_name[standby]["descr"]
  assert f'{{"{standby}", {{PERSISTENT, BOOL, "0"}}}}' in PARAMS_KEYS_PATH.read_text(encoding="utf-8")
  for name in ("Pv5ParkedHudBrightness", "Pv5ParkedCommaBrightness"):
    value = by_name[name]
    assert (value["min"], value["max"], value["default"], value["unit"]) == (0, 100, 0, 1)
    assert any(name in section["items"] for section in dashcam["sections"])
    assert f'{{"{name}", {{PERSISTENT, INT, "0"}}}}' in PARAMS_KEYS_PATH.read_text(encoding="utf-8")
  assert f'{{"{PARAM}", {{PERSISTENT, BOOL}}}}' in PARAMS_KEYS_PATH.read_text(encoding="utf-8")


def test_park_ssh_toggle_appears_in_incident_reports_with_registration_status(settings, monkeypatch):
  from openpilot.common import pv5_park_ssh
  from openpilot.selfdrive.carrot.server.features import settings as feature
  from openpilot.selfdrive.carrot.server.services.settings import settings_cache

  groups, by_name, groups_list = group_index(settings)
  item = by_name[pv5_park_ssh.PARAM]
  assert (item["control"], item["default"]) == ("toggle", 0)
  categories = build_menu_categories(settings, by_name)
  pv5 = next(category for category in categories if category["id"] == "PV5")
  incident = next(group for group in pv5["groups"] if group["id"] == "PV5_MAINTENANCE")
  assert any(pv5_park_ssh.PARAM in section["items"] for section in incident["sections"])
  assert "Pv5IncidentReporting" in [name for section in incident["sections"] for name in section["items"]]
  keys = ("descr", "edescr", "cdescr")
  original = {key: item[key] for key in keys}
  monkeypatch.setitem(settings_cache, "categories", categories)
  monkeypatch.setattr(feature, "HAS_PARAMS", False)
  pending = (
    "기기 등록 완료. SSH 검증 대기 중. ",
    "Device enrolled. SSH verification pending. ",
    "设备已登记。等待 SSH 验证。 ",
  )
  for enrolled, ready, expected in (
    (False, False, ("최초 등록", "Device enrollment", "需要先登记设备")),
    (False, True, ("기기 등록 완료", "Device enrolled", "设备已登记")),
    (True, False, pending),
  ):
    monkeypatch.setattr(pv5_park_ssh, "registered", lambda: enrolled, raising=False)
    monkeypatch.setattr(pv5_park_ssh, "qualified", lambda: ready)
    data = feature._settings_catalog_payload((settings, groups, by_name, groups_list), vehicle_brand="hyundai")
    entry = next(row for row in data["items_by_group"]["PV5"] if row["name"] == pv5_park_ssh.PARAM)
    for key, prefix in zip(keys, expected, strict=True):
      assert entry[key].startswith(prefix)
      assert entry[key].endswith(original[key])
    if ready:
      assert all(not entry[key].startswith(prefix) for key, prefix in zip(keys, pending, strict=True))
  assert {key: item[key] for key in keys} == original


def test_model_input_brightness_controls_are_independent_and_default_off(settings):
  _, by_name, _ = group_index(settings)
  categories = build_menu_categories(settings, by_name)
  system = next(category for category in categories if category["id"] == "SYSTEM")
  camera = next(group for group in system["groups"] if group["id"] == "SYS_CAMERA")
  names = ["ModelRoadDaylight75", "ModelWideRoadDaylight75"]
  assert camera["sections"][0]["items"] == ["UseWideCamera"]
  extras = next(c for c in categories if c["id"] == "PV5")
  brightness = next(g for g in extras["groups"] if g["id"] == "EXTRA_MODEL")
  assert brightness["sections"][0]["items"] == [*names, "ShowModelDaylight75"]

  params_keys = PARAMS_KEYS_PATH.read_text(encoding="utf-8")
  for name in names:
    item = by_name[name]
    assert (item["min"], item["max"], item["default"]) == (0, 1, 0)
    assert (item["control"], item["risk"]) == ("toggle", "high")
    assert f'{{"{name}", {{PERSISTENT, BOOL, "0"}}}}' in params_keys


def test_camera_correction_catalog_tracks_vehicle_identity_without_reloading_file(monkeypatch):
  from openpilot.selfdrive.carrot.server.features import settings as api
  from openpilot.selfdrive.carrot.server.services import settings as service

  shared = {"CameraYawTrimDeg", "ModelRoadDaylight75", "ModelWideRoadDaylight75", "ShowModelDaylight75"}
  required = {"UseWideCamera", "Pv5LaneHeightCorrection"}
  identity = None
  monkeypatch.setattr(service, "_current_car_params_identity", lambda params=None: identity)
  monkeypatch.setattr(service, "settings_cache", {**service.settings_cache, "data": None, "path": str(SETTINGS_PATH)})
  monkeypatch.setattr(api, "settings_cache", service.settings_cache)

  for identity, scope in (
    (None, "unknown"),
    (("hyundai", "KIA_PV5", False, False), "pv5"),
    (("hyundai", "KIA_EV6", False, False), "other"),
    (("hyundai", "KIA_PV5", True, False), "other"),
    (("hyundai", "KIA_PV5", False, True), "pv5"),
    (None, "unknown"),
  ):
    parts = service.get_settings_cached()
    catalog = api._settings_catalog_payload(parts, "hyundai")
    assert catalog["camera_vehicle_scope"] == scope
    extras = next(category for category in catalog["categories"] if category["id"] == "PV5")
    group_ids = {group["id"] for group in extras["groups"]}
    assert "PV5_CAMERA" not in group_ids
    assert ("EXTRA_MODEL" in group_ids) == (scope != "pv5")
    items = {item["name"] for group in catalog["items_by_group"].values() for item in group}
    menu_items = {name for cat in catalog["categories"] for group in cat["groups"]
                  for section in group["sections"] for name in section["items"]}
    for names in (parts[2].keys(), items, menu_items):
      assert shared & names == (set() if scope == "pv5" else shared)
      assert required <= names
      assert not service._RETIRED_CAMERA_SETTINGS.intersection(names)
  assert shared <= service.settings_cache["by_name"].keys()


def test_stale_camera_settings_cannot_be_read_or_applied_on_pv5(monkeypatch):
  import asyncio
  from types import SimpleNamespace
  from openpilot.selfdrive.carrot.server.features import params as api
  from openpilot.selfdrive.carrot.server.services import params as storage, settings as service

  identity = ("hyundai", "KIA_PV5", False, False)
  monkeypatch.setattr(service, "_current_car_params_identity", lambda params=None: identity)
  monkeypatch.setattr(storage, "HAS_PARAMS", True)
  monkeypatch.setattr(storage, "Params", object)
  monkeypatch.setattr(storage, "ParamKeyType", object())
  monkeypatch.setattr(storage, "get_param_values", lambda names, defaults: {})
  monkeypatch.setattr(api, "get_param_values", lambda names, defaults: {name: 1 for name in names})
  monkeypatch.setattr(api, "observe_param_values", lambda *args, **kwargs: None)
  monkeypatch.setattr(api, "append_param_change", lambda *args, **kwargs: None)
  monkeypatch.setattr(api, "is_drive_engaged", lambda request: False)

  writes = []
  monkeypatch.setattr(api, "set_param_value", lambda name, value, definition: writes.append(name))
  retired = service._RETIRED_CAMERA_SETTINGS
  shared = service._PV5_DISABLED_CAMERA_SETTINGS
  values = dict.fromkeys(retired | shared, 1)
  for name in values:
    async def body():
      return {"name": name, "value": 1}

    response = asyncio.run(api.api_param_set(SimpleNamespace(json=body)))
    assert response.status == 400
    with pytest.raises(ValueError, match="camera setting unavailable"):
      storage.set_param_value(name, 1)

  request = SimpleNamespace(query={"names": ",".join([*values, "UseWideCamera"])})
  response = asyncio.run(api.api_params_bulk(request))
  assert json.loads(response.body)["values"] == {"UseWideCamera": 1}
  preview = storage.preview_param_restore_values(values, source="reset_defaults")
  assert preview["summary"]["skipped"] == len(values)
  assert not any(entry["apply"] for entry in preview["entries"])
  assert storage.restore_param_values_from_backup(values, source="reset_defaults")["ok_cnt"] == 0
  assert storage.filter_param_backup_values(values) == {}
  assert writes == []

  identity = ("hyundai", "KIA_EV6", False, False)
  name = "CameraYawTrimDeg"
  response = asyncio.run(api.api_param_set(SimpleNamespace(json=body)))
  assert response.status == 200
  assert writes == [name]
  assert storage.filter_param_backup_values(values).keys() == shared


def test_driver_monitoring_setting_is_default_on_search_only_and_session_state_is_internal(settings, params):
  by_name = {p["name"]: p for p in params}
  enabled = by_name["DriverMonitoringEnabled"]
  assert (enabled["min"], enabled["max"], enabled["default"]) == (0, 1, 1)
  assert enabled["control"] == "toggle"
  assert enabled["risk"] == "high"
  assert enabled["search_only"] is True
  assert "DM 카메라" in enabled["descr"] and "법규" in enabled["descr"]
  assert "DM camera" in enabled["edescr"] and "laws" in enabled["edescr"]
  assert "DriverMonitoringSessionDisabled" not in by_name

  vehicle = next(category for category in settings["menu"] if category["id"] == "VEHICLE")
  driver_monitoring = next(group for group in vehicle["groups"] if group["id"] == "VEH_DM")
  assert driver_monitoring["params"][:2] == ["DriverMonitoringEnabled", "DriverMonitoringMode"]

  groups, indexed, _ = group_index(settings)
  categories = build_menu_categories(settings, indexed)
  driver_monitoring_view = next(
    group for category in categories for group in category["groups"] if group["id"] == "VEH_DM"
  )
  assert "DriverMonitoringEnabled" in driver_monitoring_view["sections"][0]["items"]
  assert driver_monitoring_view["count"] == sum(
    1 for name in driver_monitoring["params"]
    if not indexed[name].get("detail_parent") and not indexed[name].get("search_only")
  )
  assert enabled in groups[enabled["group"]]

  params_keys = PARAMS_KEYS_PATH.read_text(encoding="utf-8")
  assert '{"DriverMonitoringEnabled", {PERSISTENT, BOOL, "1"}}' in params_keys
  assert '{"DriverMonitoringSessionDisabled", {CLEAR_ON_MANAGER_START | CLEAR_ON_IGNITION_ON, BOOL}}' in params_keys


def test_vehicle_navi_can_control_exposes_route_filter_modes(settings, params):
  by_name = {p["name"]: p for p in params}
  control = by_name["VehicleNaviCanControl"]
  assert (control["min"], control["max"], control["default"]) == (0, 3, 0)
  assert control["control"] == "select"
  assert all(len(control["options"][locale]) == 4 for locale in ("ko", "en", "zh"))
  assert control["risk"] == "high"
  assert "calculated route" in control["edescr"]
  assert "VehicleSpeedCameraControlMode" in control["edescr"]

  driving = next(category for category in settings["menu"] if category["id"] == "DRIVING")
  speed = next(group for group in driving["groups"] if group["id"] == "SPEED")
  camera = next(group for group in speed["groups"] if group["id"] == "SPEED_CAMERA")
  assert "VehicleNaviCanControl" in camera["params"]

  params_keys = PARAMS_KEYS_PATH.read_text(encoding="utf-8")
  assert '{"VehicleNaviCanControl", {PERSISTENT, INT, "0"}}' in params_keys


def test_speed_bump_early_release_distance_is_exposed_in_centimeters(settings, params):
  by_name = {p["name"]: p for p in params}
  distance = by_name["AutoNaviSpeedBumpEndDistance"]
  assert (distance["min"], distance["max"], distance["default"], distance["unit"]) == (0, 5000, 200, 10)
  assert distance["display_unit"] == "distanceCm"
  assert distance["risk"] == "high"

  driving = next(category for category in settings["menu"] if category["id"] == "DRIVING")
  speed = next(group for group in driving["groups"] if group["id"] == "SPEED")
  bump = next(group for group in speed["groups"] if group["id"] == "SPEED_BUMP")
  assert "AutoNaviSpeedBumpEndDistance" in bump["params"]

  params_keys = PARAMS_KEYS_PATH.read_text(encoding="utf-8")
  assert '{"AutoNaviSpeedBumpEndDistance", {PERSISTENT, INT, "200"}}' in params_keys


def test_vehicle_navi_school_zone_control_is_opt_in(settings, params):
  by_name = {p["name"]: p for p in params}
  control = by_name["VehicleNaviSchoolZoneControl"]
  assert (control["min"], control["max"], control["default"]) == (0, 1, 0)
  assert control["control"] == "toggle"
  assert control["risk"] == "high"
  assert "PV5에서는 아직 동작하지 않음" in control["descr"]
  assert "not yet supported on the PV5" in control["edescr"]

  driving = next(category for category in settings["menu"] if category["id"] == "DRIVING")
  speed = next(group for group in driving["groups"] if group["id"] == "SPEED")
  camera = next(group for group in speed["groups"] if group["id"] == "SPEED_CAMERA")
  assert "VehicleNaviSchoolZoneControl" in camera["params"]

  params_keys = PARAMS_KEYS_PATH.read_text(encoding="utf-8")
  assert '{"VehicleNaviSchoolZoneControl", {PERSISTENT, BOOL, "0"}}' in params_keys


def test_speedcam_decel_cancel_and_section_average_settings_are_opt_in(settings, params):
  by_name = {p["name"]: p for p in params}
  master, children = "VehicleNaviDecelCancel", ("VehicleNaviDecelCancelBox", "VehicleNaviDecelCancelMobileZone",
                                                 "VehicleNaviDecelCancelBump")
  defaults = {master: 0, "VehicleNaviSectionAvgControl": 0, **{name: 1 for name in children},
              "VehicleNaviDecelCancelUnknown": 0,  # experimental: kind unknown, opt-in
              "VehicleNaviDecelCancelEarlyWarning": 0}  # experimental: wider lead window, opt-in
  for name, default in defaults.items():
    control = by_name[name]
    assert (control["min"], control["max"], control["default"]) == (0, 1, default)
    assert control["control"] == "toggle"
    assert control["risk"] == "high"
  # Per-kind toggles live in the master's detail screen; only the master is opt-in.
  assert not by_name[master].get("detail_parent")
  assert all(by_name[name]["detail_parent"] == master and by_name[name]["group"] == by_name[master]["group"]
             for name in (*children, "VehicleNaviDecelCancelUnknown",
                          "VehicleNaviDecelCancelEarlyWarning"))

  driving = next(category for category in settings["menu"] if category["id"] == "DRIVING")
  speed = next(group for group in driving["groups"] if group["id"] == "SPEED")
  camera = next(group for group in speed["groups"] if group["id"] == "SPEED_CAMERA")
  params_keys = PARAMS_KEYS_PATH.read_text(encoding="utf-8")
  for name, default in defaults.items():
    assert name in camera["params"]
    assert f'{{"{name}", {{PERSISTENT, BOOL, "{default}"}}}}' in params_keys
  for removed in ("VehicleNaviSkipBoxCamera", "VehicleNaviSkipMobileZone", "VehicleNaviSectionAvgMargin"):
    assert removed not in by_name
    assert removed not in params_keys


def test_vehicle_navi_curve_control_settings_present(settings):
  driving = next(category for category in settings["menu"] if category["id"] == "DRIVING")
  vnavi = next(group for group in driving["groups"] if group["id"] == "VNAVI")
  curve = next(group for group in vnavi["groups"] if group["id"] == "VNAVI_CURVE")
  expected = [
    "VehicleNaviCurveControl",
    "VehicleNaviCurveMppControl",
    "VehicleNaviRampCurveControl",
    "VehicleNaviCurveSpeedFactor",
    "VehicleNaviCurveCtrlEnd",
    "VehicleNaviJunctionAssist",
  ]
  for name in expected:
    assert name in curve["params"]
  params_keys = PARAMS_KEYS_PATH.read_text(encoding="utf-8")
  for name in expected:
    assert name in params_keys


def test_vehicle_navi_route_drive_setting_defaults_off(settings, params):
  by_name = {p["name"]: p for p in params}
  atc = by_name["VehicleNaviRouteDrive"]
  assert (atc["control"], atc["min"], atc["max"], atc["default"]) == ("toggle", 0, 1, 0)
  category = next(category for category in settings["menu"] if category["id"] == "ATC")
  vnavi = next(group for group in category["groups"] if group["id"] == "ATC_VNAVI")
  tbt = next(group for group in vnavi["groups"] if group["id"] == "VNAVI_TBT")
  assert "VehicleNaviRouteDrive" in tbt["params"]
  params_keys = PARAMS_KEYS_PATH.read_text(encoding="utf-8")
  assert '{"VehicleNaviRouteDrive", {PERSISTENT, BOOL, "0"}}' in params_keys
  assert params_keys.count('{"VehicleNaviRouteDrive",') == 1


def test_pv5_excludes_stock_route_controls_without_polluting_other_cars(settings, monkeypatch):
  from openpilot.selfdrive.carrot.server.services import settings as service
  groups, by_name, group_list = group_index(settings)
  categories = build_menu_categories(settings, by_name)
  stock = service.STOCK_ROUTE_CONTROLS
  assert len(stock) == 7 and stock <= by_name.keys()
  for identity, hidden in ((("hyundai", "KIA_EV4", False, False), False),
                           (("hyundai", "KIA_PV5", False, False), True),
                           (("hyundai", "KIA_PV5", True, False), False),
                           (None, False), (("hyundai", "KIA_EV4", False, False), False)):
    monkeypatch.setattr(service, "_current_car_params_identity", lambda params: identity)
    effective, _, menus, removed = filter_settings_catalog_for_brand(
      groups, group_list, categories, "hyundai" if identity else "", pv5=service.current_is_pv5())
    visible = {item["name"] for group in effective.values() for item in group}
    items = {name for cat in menus for group in cat["groups"] for section in group["sections"] for name in section["items"]}
    assert (stock & removed) == (stock if hidden else set())
    assert (stock & visible) == (set() if hidden else stock)
    assert (stock & items) == (set() if hidden else stock)
    assert "VehicleNaviCanControl" in visible


def test_tpms_position_setting_matches_device_support(params):
  by_name = {p["name"]: p for p in params}
  show_tpms = by_name["ShowTpms"]
  assert (show_tpms["min"], show_tpms["max"], show_tpms["default"]) == (0, 3, 1)
  assert "C4(MICI)는 해당 없음" in show_tpms["descr"]
  assert "Not applicable to C4 (MICI)" in show_tpms["edescr"]

  params_keys = PARAMS_KEYS_PATH.read_text(encoding="utf-8")
  assert '{"ShowTpms", {PERSISTENT, INT, "1"}}' in params_keys


def test_external_hud_brightness_and_orientation_use_catalog_controls(settings, params):
  by_name = {p["name"]: p for p in params}
  brightness = by_name["ClusterHudBrightness"]
  assert (brightness["min"], brightness["max"], brightness["default"]) == (0, 100, 0)
  assert "live_update" not in brightness

  orientation = by_name["ClusterHudOrientation"]
  assert (orientation["min"], orientation["max"], orientation["default"]) == (0, 3, 0)
  assert orientation["control"] == "select"
  assert orientation["descr"].endswith("0: 0도\n1: X\n2: 180도\n3: X")
  assert orientation["options"]["en"] == [
    "0 degrees",
    "Unsupported",
    "180 degrees",
    "Unsupported",
  ]
  panel_layout = by_name["ClusterHudPanelLayout"]
  assert (panel_layout["min"], panel_layout["max"], panel_layout["default"]) == (0, 1, 0)
  assert panel_layout["control"] == "select"
  assert panel_layout["options"]["en"] == [
    "Driving left / info right",
    "Info left / driving right",
  ]
  screen_mode = by_name["ClusterHudScreenMode"]
  assert (screen_mode["min"], screen_mode["max"], screen_mode["default"]) == (-1, 11, 8)
  for lang, key in (("ko", "descr"), ("en", "edescr"), ("zh", "cdescr")):
    assert "YOLO" in screen_mode[key] and "YOLO" in screen_mode["options"][lang][-3]
    assert screen_mode["options"][lang][-2].startswith("9. ")
    assert screen_mode["options"][lang][-1] == "PV5 AR"
  yolo = by_name["JetsonYoloEnabled"]
  assert (yolo["control"], yolo["min"], yolo["max"], yolo["default"]) == ("toggle", 0, 1, 1)
  assert '{"JetsonYoloEnabled", {PERSISTENT, BOOL, "1"}}' in PARAMS_KEYS_PATH.read_text(encoding="utf-8")
  assert screen_mode["descr"].startswith('-1: 3D 전체화면\n0: 내비/주행 리포트 자동')
  assert "8:" in screen_mode["edescr"]
  assert (by_name["JetsonHudFps"]["min"], by_name["JetsonHudFps"]["max"], by_name["JetsonHudFps"]["default"]) == (0, 4, 0)
  fusion = by_name["JetsonInputFusion"]
  assert (fusion["min"], fusion["max"], fusion["default"]) == (0, 1, 1)
  assert fusion["options"]["en"] == ["CPU baseline", "GPU fusion (default)"]
  assert screen_mode["edescr"].startswith('-1: 3D fullscreen\n0: Automatic navigation/driving report')
  assert screen_mode["cdescr"].startswith('-1: 3D全屏\n0: 自动导航/驾驶报告')

  display = next(category for category in settings["menu"] if category["id"] == "DISPLAY")
  hud = next(group for group in display["groups"] if group["id"] == "DISP_HUD")
  basic = next(group for group in hud["groups"] if group["id"] == "HUD_BASIC")
  screen = next(group for group in hud["groups"] if group["id"] == "HUD_SCREEN")
  assert basic["params"][:3] == [
    "ClusterHud",
    "ClusterHudBrightness",
    "ClusterHudOrientation",
  ]
  assert screen["params"] == [
    "ClusterHudEncoder",
    "ClusterHudScreenMode",
    "Pv5ArHighQuality",
    "Pv5ArWideCamera",
    "ClusterHudPanelLayout",
    "ClusterHudCameraViewMode",
  ]
  camera_view = by_name["ClusterHudCameraViewMode"]
  assert (camera_view["min"], camera_view["max"], camera_view["default"]) == (0, 4, 0)
  assert camera_view["control"] == "select"
  assert camera_view["options"]["ko"][2:] == ["일반 카메라", "광각 카메라", "속도 자동"]
  assert camera_view["options"]["en"][2:] == ["Narrow camera", "Wide camera", "Speed automatic"]

  params_keys = PARAMS_KEYS_PATH.read_text(encoding="utf-8")
  assert '{"ClusterHudBrightness", {PERSISTENT, INT, "0"}}' in params_keys
  assert '{"ClusterHudOrientation", {PERSISTENT, INT, "0"}}' in params_keys
  assert '{"ClusterHudPanelLayout", {PERSISTENT, INT, "0"}}' in params_keys


@pytest.mark.parametrize(("brand", "pv5"), [("hyundai", True), ("hyundai", False), ("", False)])
@pytest.mark.parametrize(("name", "title"), [
  ("Pv5ArHighQuality", "PV5 AR 고화질 영상"),
  ("Pv5ArWideCamera", "PV5 AR 초광각 카메라"),
])
def test_pv5_ar_camera_settings_are_opt_in_screen_details(settings, brand, pv5, name, title):
  groups, by_name, groups_list = group_index(settings)
  categories = build_menu_categories(settings, by_name)
  setting = by_name[name]
  assert setting["title"] == title
  assert (setting["control"], setting["min"], setting["max"], setting["default"]) == ("toggle", 0, 1, 0)
  assert (setting["detail_parent"], setting["detail_parent_value"]) == ("ClusterHudScreenMode", 11)
  assert setting["pv5_only"] is True
  assert f'{{"{name}", {{PERSISTENT, BOOL, "0"}}}}' in PARAMS_KEYS_PATH.read_text(encoding="utf-8")

  filtered, _, _, hidden = filter_settings_catalog_for_brand(groups, groups_list, categories, brand, pv5=pv5)
  names = {item["name"] for item in filtered[setting["group"]]}
  assert "ClusterHudScreenMode" in names
  assert (name in names) == pv5
  assert (name in hidden) == (not pv5)


def test_cluster_camera_preference_is_in_brightness_and_view(settings, params):
  by_name = {p["name"]: p for p in params}
  camera = by_name["ShowCameraWithCluster"]
  assert (camera["min"], camera["max"], camera["default"], camera["unit"]) == (0, 1, 0, 1)
  assert camera["descr"] == "0: 카메라 미표시(기본)\n1: 카메라 영상 표시"
  assert camera["edescr"] == "0: Hide camera (default)\n1: Show camera video"
  assert camera["cdescr"] == "0: 不显示摄像头（默认）\n1: 显示摄像头画面"

  display = next(category for category in settings["menu"] if category["id"] == "DISPLAY")
  brightness = next(group for group in display["groups"] if group["id"] == "DISP_BRIGHT")
  assert brightness["params"] == [
    "ShowCustomBrightness",
    "ShowModelView",
    "ShowCameraWithCluster",
  ]

  params_keys = PARAMS_KEYS_PATH.read_text(encoding="utf-8")
  assert '{"ShowCameraWithCluster", {PERSISTENT, INT, "0"}}' in params_keys


def test_carrot_radar_is_fixed_without_mode_or_sensitivity(settings, params):
  by_name = {p["name"]: p for p in params}
  for removed_name in (
    "RadarLeadModelMode",
    "RadarDPathMode",
    "RadarMotionMode",
    "CarrotRadarMode",
    "CarrotRadarCutInSensitivity",
  ):
    assert removed_name not in by_name
  vehicle = next(category for category in settings["menu"] if category["id"] == "VEHICLE")
  radar = next(group for group in vehicle["groups"] if group["id"] == "VEH_RADAR")
  assert radar["params"] == [
    "EnableRadarTracks",
    "RadarTrackFlip",
    "EnableCornerRadar",
  ]


def test_parameter_names_are_unique(params):
  names = [p["name"] for p in params]
  assert len(names) == len(set(names))


def test_every_declared_display_unit_is_one_the_ui_knows(params):
  declared = {p["name"]: p["display_unit"] for p in params if "display_unit" in p}
  assert declared, "the migration should have left declarations behind"
  unknown = {name: unit for name, unit in declared.items() if unit not in KNOWN_DISPLAY_UNITS}
  assert unknown == {}


def test_every_declared_control_is_one_the_ui_knows(params):
  declared = {p["name"]: p["control"] for p in params if "control" in p}
  assert declared
  unknown = {name: kind for name, kind in declared.items() if kind not in KNOWN_CONTROL_KINDS}
  assert unknown == {}


# "raw" is the absence of a unit, so declaring it only adds noise.
def test_no_parameter_declares_the_empty_unit(params):
  assert [p["name"] for p in params if p.get("display_unit") == "raw"] == []


def test_a_percent_parameter_still_carries_its_unit(params):
  by_name = {p["name"]: p for p in params}
  # The parameter behind the cruise-speed incident; its unit must survive.
  assert by_name["ApplyModelSpeed"]["display_unit"] == "percent"
  assert by_name["TFollowDecelBoost"]["display_unit"] == "percent"


def test_steer_ratio_rate_has_safe_catalog_and_registry_defaults(params):
  by_name = {p["name"]: p for p in params}
  steer_ratio_rate = by_name["SteerRatioRate"]
  assert (steer_ratio_rate["min"], steer_ratio_rate["max"], steer_ratio_rate["default"]) == (30, 200, 100)
  assert steer_ratio_rate["display_unit"] == "percent"

  params_keys = PARAMS_KEYS_PATH.read_text(encoding="utf-8")
  assert '{"SteerRatioRate", {PERSISTENT, INT, "100"}}' in params_keys


def test_control_overrides_land_on_parameters_that_need_them(params):
  by_name = {p["name"]: p for p in params}
  # Range inference would make these sliders, which is why they are pinned.
  assert by_name["ShowPathMode"]["control"] == "select"
  assert by_name["SoundLanguageSetting"]["control"] == "select"


def test_declared_options_cover_every_value_in_range(params):
  """Labels are indexed from `min`, so a short list silently blanks a choice."""
  declared = {p["name"]: p for p in params if "options" in p}
  assert declared

  for name, p in declared.items():
    span = p["max"] - p["min"] + 1
    for language, labels in p["options"].items():
      assert language in {"ko", "en", "zh"}, f"{name}: unexpected language {language}"
      assert isinstance(labels, list), f"{name}.{language} must be a list"
      assert len(labels) == span, f"{name}.{language} has {len(labels)} labels for {span} values"
      assert all(isinstance(label, str) and label for label in labels), f"{name}.{language} has an empty label"


def test_option_labels_exist_in_every_supported_language(params):
  for p in (p for p in params if "options" in p):
    assert set(p["options"]) == {"ko", "en", "zh"}, p["name"]


def test_every_declared_risk_is_one_the_ui_knows(params):
  declared = {p["name"]: p["risk"] for p in params if "risk" in p}
  unknown = {name: level for name, level in declared.items() if level not in KNOWN_RISK_LEVELS}
  assert unknown == {}


def test_the_incident_parameter_is_flagged_risky(params):
  # ApplyModelSpeed at -1 pins cruise to 5 km/h — the parameter this whole
  # effort started from. It stays marked so its warning badge shows.
  by_name = {p["name"]: p for p in params}
  assert by_name["ApplyModelSpeed"].get("risk") == "high"


def test_declared_numeric_bounds_stay_intact(params):
  """The migration rewrote the whole file, so the values it did not touch
  have to be exactly what they were."""
  by_name = {p["name"]: p for p in params}
  assert (by_name["ApplyModelSpeed"]["min"], by_name["ApplyModelSpeed"]["max"]) == (-120, 120)
  assert by_name["ApplyModelSpeed"]["default"] == 0
  assert by_name["TFollowDecelBoost"]["unit"] == 10


def test_live_geometry_has_zero_default_and_no_enable_switch(settings, params):
  from openpilot.selfdrive.carrot.server.services.params import clamp_numeric
  by_name = {p['name']: p for p in params}
  assert 'CenterToFrontRatioEnabled' not in by_name
  ratio = by_name['CenterToFrontRatio']
  assert (ratio['min'], ratio['nonzero_min'], ratio['max'], ratio['default'], ratio['unit']) == (0, 31, 69, 0, 1)
  assert ratio['display_unit'] == 'percent'
  assert not ratio.get('detail_parent') and not ratio.get('hidden_brands')
  assert ratio['risk'] == 'high'
  keys = PARAMS_KEYS_PATH.read_text(encoding='utf-8')
  assert '{"CenterToFrontRatio", {PERSISTENT, INT, "0"}}' in keys
  assert '{"CenterToFrontRatioEnabled", {PERSISTENT, BOOL}}' in keys  # Migration only, no recreated default.
  categories = build_menu_categories(settings, by_name)
  section = next(section for category in categories for group in category['groups'] for section in group['sections']
                 if 'SteerActuatorDelay' in section['items'])
  assert section['items'].index(ratio['name']) == section['items'].index('SteerActuatorDelay') + 1
  for raw, expected in ((0, 0), (1, 31), (30, 31), (40, 40), (60, 60), (99, 69)):
    assert clamp_numeric(raw, ratio) == expected
  assert clamp_numeric(1, by_name['SteerActuatorDelay']) == 1
  assert '재시작 없이' in ratio['descr']
  assert 'without restarting' in ratio['edescr']
  assert set(ratio['zero_label']) == {'ko', 'en', 'zh'}


def test_declared_nonzero_min_and_zero_labels_are_well_formed(params):
  for item in params:
    if 'nonzero_min' in item:
      assert item['min'] == item['default'] == 0
      assert 0 < item['nonzero_min'] <= item['max']
      assert set(item['zero_label']) == {'ko', 'en', 'zh'}


def test_carrot_cruise_mode(params):
  assert all(p['name'] != 'CarrotParallaxV4' for p in params)
  item = next(p for p in params if p['name'] == 'CarrotCruiseMode')
  assert (item['min'], item['default'], item['max'], item['unit']) == (0, 0, 3, 1)
  assert item['related'] == ['LfaButtonMode', 'ParallaxLaneAssist', 'CarrotCruiseDecel', 'CarrotCruiseAtcDecel']
  assist = next(p for p in params if p['name'] == 'ParallaxLaneAssist')
  assert (assist['min'], assist['default'], assist['max'], assist['control']) == (0, 0, 1, 'toggle')
  assert assist['related'] == ['CarrotCruiseMode']
  assert '{"ParallaxLaneAssist", {PERSISTENT, BOOL, "0"}}' in PARAMS_KEYS_PATH.read_text(encoding='utf-8')
  button = next(p for p in params if p['name'] == 'LfaButtonMode')
  assert 'CarrotCruiseMode' in button['related']
  assert '일반 크루즈는 별도' in item['descr'] and '일반 크루즈는 별도' in button['descr']
  assert '부팅 시 꺼짐' in item['descr'] and '회색' in item['descr'] and '녹색' in item['descr']
  for key in ('descr', 'edescr', 'cdescr'):
    assert [line[:2] for line in item[key].splitlines()[1:5]] == ['0:', '1:', '2:', '3:']
    assert 'Jetson' in item[key] and 'Parallax' in item[key] and 'Carrot' in item[key]


def test_pv5_height_toggle_roundtrip(settings, monkeypatch):
  from types import SimpleNamespace
  from openpilot.selfdrive.carrot.server.services import params as service

  key = 'Pv5LaneHeightCorrection'
  _, index, _ = group_index(settings)
  item = index[key]
  groups = build_menu_categories(settings, index)
  assert [(c['id'], g['id']) for c in groups for g in c['groups']
          for section in g['sections'] if key in section['items']] == [('PV5', 'PV5_ASSIST')]
  assert (item['control'], item['default'], item['risk']) == ('toggle', 0, 'high')
  assert 'Pv5LaneBoundaryAssist' not in index
  assert '{"Pv5LaneHeightCorrection", {PERSISTENT, BOOL, "0"}}' in PARAMS_KEYS_PATH.read_text(encoding='utf-8')
  stored = {}
  native = SimpleNamespace(get_type=lambda name: 'BOOL', put_bool=stored.__setitem__,
                           get_bool=lambda name: stored.get(name, False))
  monkeypatch.setattr(service, 'Params', lambda: native)
  monkeypatch.setattr(service, 'HAS_PARAMS', True)
  monkeypatch.setattr(service, 'ParamKeyType', SimpleNamespace(BOOL='BOOL'))
  for value in (1, 0, True, False):
    service.set_param_value(key, value, item)
    assert stored[key] is bool(value)
    assert service._read_param_value(native, key, None) is bool(value)


def test_pv5_cutin_accel_hold_toggle_roundtrip(settings, monkeypatch):
  from types import SimpleNamespace
  from openpilot.selfdrive.carrot.server.services import params as service

  key = 'Pv5CutInAccelHold'
  _, index, _ = group_index(settings)
  item = index[key]
  groups = build_menu_categories(settings, index)
  assert [(c['id'], g['id']) for c in groups for g in c['groups']
          for section in g['sections'] if key in section['items']] == [('PV5', 'PV5_ASSIST')]
  assert (item['control'], item['default'], item['risk']) == ('toggle', 0, 'high')
  assert '다음 주행 시작' in item['descr']
  assert '자동 제동 기능은 아님' in item['descr']
  assert '{"Pv5CutInAccelHold", {PERSISTENT, BOOL, "0"}}' in PARAMS_KEYS_PATH.read_text(encoding='utf-8')
  stored = {}
  native = SimpleNamespace(get_type=lambda name: 'BOOL', put_bool=stored.__setitem__,
                           get_bool=lambda name: stored.get(name, False))
  monkeypatch.setattr(service, 'Params', lambda: native)
  monkeypatch.setattr(service, 'HAS_PARAMS', True)
  monkeypatch.setattr(service, 'ParamKeyType', SimpleNamespace(BOOL='BOOL'))
  for value in (1, 0, True, False):
    service.set_param_value(key, value, item)
    assert stored[key] is bool(value)
    assert service._read_param_value(native, key, None) is bool(value)


def test_pv5_longitudinal_radar_modes_share_high_risk_default_off_parent(settings, params):
  names = {item["name"]: item for item in params}
  parent = names["Pv5LongitudinalAssist"]
  model = names["Pv5ModelRadarAssist"]
  dec = names["Pv5RadarDec"]
  assert parent["title"] == "종방향 제어 방식"
  assert (parent["control"], parent["risk"], parent["default"]) == ("toggle", "high", 0)
  assert model["detail_parent"] == dec["detail_parent"] == "Pv5LongitudinalAssist"
  assert all(item["risk"] == "high" and item["default"] == 0 for item in (model, dec))
  assert "실험 모드가 필요하지 않음" in model["descr"]
  assert "실험 모드도 켜야" in dec["descr"]
  assert "모델 중심 모드가 레이더 DEC보다 우선" in parent["descr"]
  assert "하위 기능을 모두 끔" in parent["descr"]
  far = names["Pv5FarRadarApproach"]
  assert (far["detail_parent"], far["risk"], far["default"]) == ("Pv5LongitudinalAssist", "high", 0)
  assert '{"Pv5FarRadarApproach", {PERSISTENT, BOOL, "0"}}' in PARAMS_KEYS_PATH.read_text(encoding="utf-8")
  assist = next(group for group in settings["menu"] if group["id"] == "PV5")["groups"]
  assist = next(group for group in assist if group["id"] == "PV5_ASSIST")
  assert "Pv5SccDecelAssist" in assist["params"]
  assert "Pv5CutInAccelHold" in assist["params"]


def test_pv5_longitudinal_parent_keeps_child_choices(settings, monkeypatch):
  from types import SimpleNamespace
  from openpilot.selfdrive.carrot.server.services import params as service

  parent, dec, model = 'Pv5LongitudinalAssist', 'Pv5RadarDec', 'Pv5ModelRadarAssist'
  _, index, _ = group_index(settings)
  stored = {}
  native = SimpleNamespace(get_type=lambda name: 'BOOL', put_bool=stored.__setitem__,
                           get_bool=lambda name: stored.get(name, False))
  monkeypatch.setattr(service, 'Params', lambda: native)
  monkeypatch.setattr(service, 'HAS_PARAMS', True)
  monkeypatch.setattr(service, 'ParamKeyType', SimpleNamespace(BOOL='BOOL'))
  for name in (parent, dec, model):
    service.set_param_value(name, 1, index[name])
  for key in (parent, dec, model):
    service.set_param_value(key, 0, index[key])
    assert stored == {name: name != key for name in (parent, dec, model)}
    service.set_param_value(key, 1, index[key])


@pytest.mark.parametrize("brand", ["hyundai", "toyota", "gm", "honda", "ford", "tesla", "volkswagen"])
def test_shared_longitudinal_mode(settings, brand):
  groups, by_name, groups_list = group_index(settings)
  categories = build_menu_categories(settings, by_name)
  filtered, _, visible, hidden = filter_settings_catalog_for_brand(groups, groups_list, categories, brand)
  key = "LongitudinalControlMode"
  assert key not in hidden and "Pv5PureE2E" not in by_name
  assert key in {item["name"] for items in filtered.values() for item in items}
  paths = [(c["ko"], g["ko"], s["ko"]) for c in visible for g in c["groups"] for s in g["sections"] if key in s["items"]]
  assert paths == [("추가 기능", "가감속", None)]
  parts = (settings, groups, by_name, groups_list)
  item = with_vehicle_longitudinal_mode(parts, (brand, "OTHER", False, False))[2][key]
  assert (item["control"], item["min"], item["max"], item["default"]) == ("select", 1, 4, 1)
  assert item["options"] == {
    "ko": ["1 캐럿 순정", "2 콤마 1.0 융합 MPC", "3 모델 네이티브", "4 모델 네이티브 플러스"],
    "en": ["1 Standard Carrot", "2 comma 1.0 Fusion MPC", "3 Native Model", "4 Native Model Plus"],
    "zh": ["1 Carrot 原版", "2 comma 1.0 融合 MPC", "3 模型原生", "4 模型原生增强"],
  }
  assert '{"LongitudinalControlMode", {PERSISTENT, INT, "1"}}' in PARAMS_KEYS_PATH.read_text(encoding="utf-8")


def test_enforcement_mode_is_scoped_without_mutating_the_cache(settings):
  key = "LongitudinalControlMode"
  parts = (settings, *group_index(settings))
  for identity in (None, ("hyundai", "KIA_PV5", True, False), ("hyundai", "KIA_PV5", False, True),
                   ("toyota", "KIA_PV5", False, False)):
    data, groups, by_name, _ = with_vehicle_longitudinal_mode(parts, identity)
    assert by_name[key]["max"] == 4
    assert next(x for x in data["params"] if x["name"] == key) is by_name[key]
    assert next(x for group in groups.values() for x in group if x["name"] == key) is by_name[key]
  item = with_vehicle_longitudinal_mode(parts, ("hyundai", "KIA_PV5", False, False))[2][key]
  assert (item["max"], item["default"]) == (5, 1)
  assert {k: v[4] for k, v in item["options"].items()} == {
    "ko": "5 모델 네이티브 + 단속 감속", "en": "5 Native Model + Speed Enforcement", "zh": "5 模型原生 + 测速减速",
  }


@pytest.mark.parametrize("brand", ["hyundai", "toyota", "gm", "honda", "ford", "tesla", "volkswagen"])
def test_shared_lateral_mode(settings, brand):
  groups, by_name, groups_list = group_index(settings)
  categories = build_menu_categories(settings, by_name)
  filtered, _, visible, hidden = filter_settings_catalog_for_brand(groups, groups_list, categories, brand)
  key = "LateralControlMode"
  assert key not in hidden
  assert key in {item["name"] for items in filtered.values() for item in items}
  paths = [(c["ko"], g["id"], g["ko"], s["ko"]) for c in visible for g in c["groups"] for s in g["sections"] if key in s["items"]]
  assert paths == [("추가 기능", "EXTRA_LAT", "조향", None)]
  parts = (settings, groups, by_name, groups_list)
  item = with_vehicle_lateral_mode(parts, (brand, "OTHER", False, False))[2][key]
  assert (item["control"], item["min"], item["max"], item["default"]) == ("select", 1, 2, 1)
  assert item["options"] == {
    "ko": ["1 캐럿 순정", "2 모델 네이티브"],
    "en": ["1 Standard Carrot", "2 Native Model"],
    "zh": ["1 Carrot 原版", "2 模型原生"],
  }
  assert '{"LateralControlMode", {PERSISTENT, INT, "1"}}' in PARAMS_KEYS_PATH.read_text(encoding="utf-8")


def test_added_settings_grouped_once(settings):
  _, by_name, _ = group_index(settings)
  categories = build_menu_categories(settings, by_name)
  extras = next(c for c in categories if c["ko"] == "추가 기능")
  groups = {g["id"]: [name for s in g["sections"] for name in s["items"]] for g in extras["groups"]}
  assert groups["EXTRA_LAT"] == ["LateralControlMode"]
  assert groups["EXTRA_LONG"] == ["LongitudinalControlMode"]
  assert groups["EXTRA_MODEL"] == ["ModelRoadDaylight75", "ModelWideRoadDaylight75", "ShowModelDaylight75"]
  assert groups["EXTRA_JETSON"] == ["JetsonHudFps", "JetsonInputFusion", "ClusterHudNavDriveScale", "JetsonYoloEnabled"]
  assert groups["EXTRA_CANFD"] == ["CanfdBlinkerControl", "CanfdBlinkerTest"]
  assert {k for k, item in by_name.items() if item["group"] == "PV5"} <= {k for keys in groups.values() for k in keys}
  menu = [k for c in categories for g in c["groups"] for s in g["sections"] for k in s["items"]]
  assert sorted(menu) == sorted(by_name)


def test_pv5_smoothed_steering_catalog_and_existing_time(settings):
  groups, by_name, groups_list = group_index(settings)
  parts = settings, groups, by_name, groups_list
  key = "LateralControlMode"
  for identity in (None, ("hyundai", "KIA_PV5", True, False), ("hyundai", "KIA_PV5", False, True),
                   ("hyundai", "KIA_EV6", False, False), ("hyundai", "KIA_PV5", False, False)):
    data, view, names, _ = with_vehicle_lateral_mode(parts, identity)
    maximum = 3 if identity == ("hyundai", "KIA_PV5", False, False) else 2
    item = names[key]
    assert item["max"] == maximum and item["default"] == 1 and item["risk"] == "high"
    assert all(len(labels) == maximum for labels in item["options"].values())
    assert next(p for p in data["params"] if p["name"] == key) is item
    assert next(p for p in view[item["group"]] if p["name"] == key) is item
    assert by_name[key]["max"] == 3
  assert "평활화" in by_name[key]["options"]["ko"][2]
  assert all("LatSmoothSec" in by_name[key][k] for k in ("descr", "edescr", "cdescr"))
  assert [by_name["LatSmoothSec"][k] for k in ("min", "max", "default", "unit")] == [1, 30, 13, 1]


@pytest.mark.parametrize("maximum,value,status", [(3, 3, 200), (3, "3", 200), (2, 3, 400), (2, 2, 200), (3, 4, 400)])
def test_steering_web_write_cannot_clamp_a_stale_selection_to_raw(monkeypatch, maximum, value, status):
  import asyncio
  from types import SimpleNamespace
  from openpilot.selfdrive.carrot.server.features import params as api

  key = "LateralControlMode"
  writes = []
  item = {"min": 1, "max": maximum, "default": 1}
  monkeypatch.setattr(api, "get_settings_cached", lambda: ({}, {}, {key: item}, []))
  monkeypatch.setattr(api, "get_param_values", lambda *args: {key: 1})
  monkeypatch.setattr(api, "set_param_value", lambda name, v, p: writes.append((name, v)))
  monkeypatch.setattr(api, "is_drive_engaged", lambda request: False)
  monkeypatch.setattr(api, "append_param_change", lambda *args, **kwargs: None)

  async def body():
    return {"name": key, "value": value}

  response = asyncio.run(api.api_param_set(SimpleNamespace(json=body)))
  assert response.status == status
  assert writes == ([(key, int(value))] if status == 200 else [])
