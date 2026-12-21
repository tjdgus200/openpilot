"""StatusReader tests use capnp-like objects (not just plain dictionaries)."""
from types import SimpleNamespace

from openpilot.system.parkview.status import StatusReader, _climate_group


NOW = 10_000_000_000
BOOT = 20_000_000_000


class CapnpList:
  """Faithful iterable shape for capnp List readers, which are not Python lists."""
  def __init__(self, values):
    self._values = values

  def __iter__(self):
    return iter(self._values)


def event(data, *, age=100_000_000, valid=True, stamp_key="log_mono_time"):
  return {"valid": valid, stamp_key: (BOOT if stamp_key == "boot_mono_time" else NOW) - age, "data": data}


def base(*, deep=False, wake=False, gear="park", speed=0.0, car=True, cp=True, device_started=True):
  services = {
    "deviceState": event(SimpleNamespace(started=device_started, pv5ParkOffroad=deep,
                                         pv5ParkWakePending=wake, powerDrawW=4.2,
                                         freeSpacePercent=60.0, cpuTempC=CapnpList([44.0, 47.0]),
                                         networkType="wifi", batteryPercent=95)),
    "carControl": event(SimpleNamespace(enabled=False, latActive=False, longActive=False)),
    "selfdriveState": event(SimpleNamespace(enabled=False)),
    "pandaStates": event(CapnpList([SimpleNamespace(ignitionLine=True, ignitionCan=False)]),
                         stamp_key="boot_mono_time"),
  }
  if car:
    services["carState"] = event(SimpleNamespace(gearShifter=gear, vEgo=speed, doorOpen=False,
                                                 vEgoRaw=speed, canValid=True, canTimeout=False,
                                                 standstill=abs(speed) <= 0.1, gasPressed=False,
                                                 pv5ChargeInputMonoTime=BOOT - 100_000_000,
                                                 seatbeltUnlatched=False))
  services["carControl"] = event(SimpleNamespace(enabled=False, latActive=False, longActive=False))
  services["selfdriveState"] = event(SimpleNamespace(enabled=False, active=False, state="disabled"))
  params = SimpleNamespace(brand="hyundai", carFingerprint="KIA_PV5", notCar=False) if cp else None
  return {"now_ns": NOW, "boot_ns": BOOT, "services": services, "car_params": params}


def reader(data):
  return StatusReader(lambda: data, clock_ns=lambda: NOW)


def test_climate_boolean_mapping_accepts_bool_and_binary_codes_only():
  values = {row["label"].split(" (", 1)[0]: row["value"] for row in
            _climate_group({"pv5_hvac_on": (1, BOOT / 1e9),
                            "pv5_compressor_running_candidate": (True, BOOT / 1e9),
                            "pv5_recirc_code": (3, BOOT / 1e9)}, BOOT)["items"]}
  assert values["실내 공조 상태 추정"] == "켜짐"
  assert values["압축기 운전 상태 추정"] == "가동"
  assert values["공기 유입 모드 추정"] is None


def test_realistic_deep_park_needs_no_running_stack_or_carparams_stream():
  data = base(deep=True, car=False, cp=False, device_started=False)
  status = reader(data)
  assert status.snapshot()["mode"] == "low_power"
  assert status.snapshot()["parked"] is True
  # Remains admissible well after the card/carParams publishers have stopped.
  data["now_ns"] += 60_000_000_000
  data["boot_ns"] += 60_000_000_000
  row = data["services"]["deviceState"]
  row["log_mono_time"] = data["now_ns"] - 100_000_000
  assert reader(data).snapshot()["mode"] == "low_power"


def test_wake_pending_revokes_deep_attestation():
  result = reader(base(deep=True, wake=True, car=False, cp=False, device_started=False)).snapshot()
  assert result["parked"] is False
  assert result["mode"] == "unavailable"


def test_awake_p_uses_current_carcontrol_and_exits_immediately_on_drive():
  data = base()
  assert reader(data).snapshot()["mode"] == "parked"
  data["services"]["carState"] = event(SimpleNamespace(gearShifter="drive", vEgo=0.2,
                                                          doorOpen=False, seatbeltUnlatched=False))
  assert reader(data).snapshot()["parked"] is False


def test_admission_only_preserves_last_display_samples():
  data = base()
  data["services"]["peripheralState"] = event(SimpleNamespace(voltage=12000, current=500))
  status = reader(data)
  assert status.snapshot(admission_only=True) == {"parked": True, "mode": "parked"}
  data["services"].pop("peripheralState")
  data["services"].pop("carState")
  groups = status.snapshot()["groups"]
  values = {row["label"]: row["value"] for group in groups for row in group["items"]}
  assert values["콤마 입력 전력"] == "6.00 W"
  assert values["변속기"] == "주차"


def test_non_pv5_and_missing_car_identity_are_rejected_without_attestation():
  data = base()
  data["car_params"].carFingerprint = "KIA_EV6"
  assert reader(data).snapshot()["mode"] == "unavailable"
  data = base(cp=False)
  assert reader(data).snapshot()["mode"] == "unavailable"


def test_stale_hardware_carcontrol_and_boot_clock_panda_inputs_are_rejected():
  data = base(deep=True, car=False, cp=False)
  data["services"]["deviceState"] = event(data["services"]["deviceState"]["data"], age=2_000_000_000)
  assert reader(data).snapshot()["mode"] == "unavailable"
  data = base()
  data["services"]["carControl"] = event(SimpleNamespace(latActive=True, longActive=False))
  assert reader(data).snapshot()["parked"] is False
  data = base()
  data["services"]["pandaStates"] = event(CapnpList([SimpleNamespace(ignitionLine=True, ignitionCan=False)]),
                                            age=2_000_000_000, stamp_key="boot_mono_time")
  assert reader(data).snapshot()["parked"] is False


def test_missing_boolean_values_render_unknown_and_speed_is_kmh_korean():
  data = base(speed=10.0)
  data["services"]["carState"]["data"] = SimpleNamespace(gearShifter="park", vEgo=10.0,
                                                          canValid=True, canTimeout=False)
  result = reader(data).snapshot()
  vehicle = next(group for group in result["groups"] if group["title"] == "차량")
  values = {item["label"]: item["value"] for item in vehicle["items"]}
  assert values["속도"] == "36 km/h"
  assert values["운전석 문"] is None and values["안전벨트"] is None


class FakeBatteryPublisher:
  def __init__(self):
    self.calls = 0
    self.closes = 0
    self.sweeps = SimpleNamespace(voltage_sample=(4000, BOOT / 1e9 - 0.2), current_sample=(-75, BOOT / 1e9 - 0.2))

  def parked_can(self, now, *, clock, include_climate=False):
    assert include_climate
    self.climate_samples = {"pv5_hvac_on": (0, now - 0.1), "pv5_blower_stage": (0, now - 0.1),
                            "pv5_ambient_c": (5.5, now - 0.1), "pv5_blower_load_index": (0, now - 0.1),
                            "pv5_blower_target_count": (512, now - 0.1),
                            "pv5_blower_actual_count": (508, now - 0.1),
                            "pv5_climate_controller_voltage_v": (12.4, now - 0.1),
                            "pv5_compressor_running_candidate": (False, now - 0.1),
                            "pv5_cabin_temp_primary_c": (21.5, now - 0.1),
                            "pv5_recirc_code": (1, now - 0.1)}
    self.calls += 1
    return {"version": 1, "sampled_at": now,
            "can_estimates": {"can_soc_235_percent": {"value": 72.5, "age_s": 0.2},
                              "can_soc_2fa_percent": {"value": 71.0, "age_s": 0.3},
                              "can_pack_power_kw": {"value": -3.0, "age_s": 0.2}},
            "fields": {"max_temp_c": {"value": 32.0, "age_s": 0.4},
                       "min_temp_c": {"value": 27.0, "age_s": 0.4},
                       "coolant_inlet_c": {"value": 25.0, "age_s": 0.4},
                       "cell_voltages_v": {"value": (3.8,) * 107 + (3.9,), "age_s": 0.2}},
            "can_thermal_estimates": {"pack_heater_kw_est": {"value": 0.0, "age_s": 0.2},
                                      "compressor_rpm_est": {"value": 4007, "age_s": 0.2}},
            "can_climate_power_estimates": {"compressor_kw_est": {"value": 1.234, "age_s": 0.2},
                                            "cabin_ptc_kw_est": {"value": 0.0, "age_s": 0.2}},
            "can_coolant_estimates": {"coolant_temp_b_c": {"value": 20, "age_s": 0.2}},
            "can_regen_limits": {"can_regen_limit_kw": {"value": 40, "age_s": 0.2}}}

  def close(self, *, keep_can=False):
    self.closes += 1


def test_details_lazily_reuse_passive_ev_decoder_and_p_exit_hides_values():
  data = base()
  instances = []
  def factory():
    instances.append(FakeBatteryPublisher())
    return instances[-1]
  status = StatusReader(lambda: data, battery_factory=factory)
  assert status.snapshot(details=False)["mode"] == "parked"
  assert instances == []
  result = status.snapshot(details=True)
  values = {item["label"].split(" (", 1)[0]: item["value"] for group in result["groups"]
            if group["title"] == "배터리·충전" for item in group["items"]}
  assert values["배터리 잔량"] == "72.5%"
  assert values["배터리 전압"] == "400.0 V"
  assert values["팩 전력"] == "-3.00 kW"
  assert values["팩 전류"] == "-7.5 A"
  assert values["최고 배터리 온도"] == "32.0 °C"
  assert values["배터리 잔량 보조값"] == "71.0%"
  assert values["셀 최고 전압"] == "3.900 V"
  assert values["셀 최저 전압"] == "3.800 V"
  assert values["셀 전압차"] == "100 mV"
  assert values["BMS 회생 한도"] == "40.00 kW"
  climate = next(group for group in result["groups"] if group["title"] == "공조·열관리")
  thermal = {item["label"].split(" (", 1)[0]: item["value"] for item in climate["items"]}
  assert list(thermal.items())[:3] == [("압축기 전력 추정", "1.23 kW"),
                                      ("실내 PTC 히터 전력 추정", "0.00 kW"),
                                      ("압축기·PTC 합계 추정", "1.23 kW")]
  assert thermal["배터리 냉각수 In"] == "25 °C"
  assert thermal["배터리 냉각수 Out"] == "20 °C"
  assert thermal["배터리 히터 전력"] == "0.00 kW"
  assert thermal["컴프레서 원시 카운트"] == "4007"
  assert thermal["실내 공조 상태 추정"] == "꺼짐"
  assert thermal["송풍 단계 추정"] == "0단"
  assert thermal["송풍기 부하 지표 추정"] == "0"
  assert thermal["외기 온도 추정"] == "5.5 °C"
  assert thermal["송풍 목표 원시 카운트"] == "512"
  assert thermal["송풍 실제 원시 카운트"] == "508"
  assert thermal["공조 제어기 전압 추정"] == "12.4 V"
  assert thermal["압축기 운전 상태 추정"] == "정지"
  assert thermal["실내 온도 추정"] == "21.5 °C"
  assert thermal["공기 유입 모드 추정"] == "내기 순환"
  assert instances[0].calls == 1
  data["services"]["carState"] = event(SimpleNamespace(gearShifter="drive", vEgo=1.0, vEgoRaw=1.0,
                                                        canValid=True, canTimeout=False, standstill=False,
                                                        gasPressed=False))
  exited = status.snapshot(details=True)
  assert exited["parked"] is False
  assert instances[0].calls == 1
  climate = next(group for group in exited["groups"] if group["title"] == "공조·열관리")
  thermal = {item["label"].split(" (", 1)[0]: item["value"] for item in climate["items"]}
  assert thermal["배터리 히터 전력"] == "0.00 kW"  # cached detail; no new CAN read while onroad
  assert thermal["압축기 전력 추정"] is None
  assert thermal["실내 PTC 히터 전력 추정"] is None
  assert thermal["압축기·PTC 합계 추정"] is None
  status.close()


def test_climate_power_uses_only_current_snapshot_and_ages_each_source():
  data = base()
  battery = FakeBatteryPublisher()
  status = StatusReader(lambda: data, battery_factory=lambda: battery)
  original_read = battery.parked_can
  compressor = {"value": 0.0, "age_s": 0.0}
  ptc = {"value": 2.456, "age_s": 0.0}
  candidates = {"compressor_kw_est": compressor, "cabin_ptc_kw_est": ptc}
  elapsed = 0.0
  def read(now, **kwargs):
    packet = original_read(now, **kwargs)
    packet["sampled_at"] = now - elapsed
    packet["can_climate_power_estimates"] = candidates
    packet["can_thermal_estimates"]["pack_heater_kw_est"]["value"] = 4.3
    return packet
  battery.parked_can = read

  def power_rows():
    climate = next(group for group in status.snapshot(details=True)["groups"] if group["title"] == "공조·열관리")
    return [item["value"] for item in climate["items"][:3]]

  assert power_rows() == ["0.00 kW", "2.46 kW", "2.46 kW"]
  ptc["age_s"] = 0.5
  assert power_rows() == ["0.00 kW", "2.46 kW", None]  # different source times
  elapsed = 0.01
  assert power_rows() == ["0.00 kW", None, None]
  del candidates["compressor_kw_est"]
  ptc["age_s"] = 0.1
  assert power_rows() == [None, "2.46 kW", None]

  candidates["compressor_kw_est"] = compressor
  for bad_value in (True, "1.0", -0.1, 5.09, float("nan"), float("inf"), None):
    compressor["value"] = bad_value
    assert power_rows() == [None, "2.46 kW", None]
  compressor["value"] = 0.125
  for bad_age in (True, "0.1", -0.1, float("nan"), float("inf"), None):
    compressor["age_s"] = bad_age
    assert power_rows() == [None, "2.46 kW", None]
  compressor["age_s"] = 0.1
  assert power_rows() == ["0.12 kW", "2.46 kW", "2.58 kW"]
  elapsed = 0.51
  assert power_rows() == [None, None, None]
  elapsed = -0.01
  assert power_rows() == [None, None, None]
  status.close()


def test_can_display_cache_keeps_partial_zero_fields_through_reader_pause_and_long_gap():
  data = base()
  instances = []
  def factory():
    instances.append(FakeBatteryPublisher())
    return instances[-1]
  status = StatusReader(lambda: data, battery_factory=factory)
  def readings(result):
    return {item["label"].split(" (", 1)[0]: item for group in result["groups"]
            if group["title"] == "배터리·충전" for item in group["items"]}
  response = status.snapshot(details=True)
  first = readings(response)
  assert first["배터리 잔량"]["value"] == "72.5%"
  first_climate = next(group for group in response["groups"] if group["title"] == "공조·열관리")
  assert {item["label"].split(" (", 1)[0]: item["value"] for item in first_climate["items"]}["배터리 히터 전력"] == "0.00 kW"
  status.snapshot(details=False)  # tab exit pauses the passive reader
  data["boot_ns"] += 8_000_000_000
  data["services"]["pandaStates"]["boot_mono_time"] = data["boot_ns"] - 100_000_000
  partial = instances[0]
  partial.parked_can = lambda now, *, clock, include_climate: {"fields": {"min_temp_c": {"value": 0, "age_s": 0.1}},
                                              "can_estimates": {"can_soc_2fa_percent": {"value": 74.0, "age_s": 0.1}}}
  response = status.snapshot(details=True)
  second = readings(response)
  assert second["배터리 잔량"]["value"] == "72.5%"
  assert second["배터리 잔량 보조값"]["value"] == "74.0%"
  assert second["최저 배터리 온도"]["value"] == "0.0 °C"
  assert "8.2초 전" in second["배터리 잔량"]["label"]
  assert second["팩 전력"]["value"] == "-3.00 kW"
  second_climate = next(group for group in response["groups"] if group["title"] == "공조·열관리")
  held_switch = next(item for item in second_climate["items"] if item["label"].startswith("실내 공조 상태 추정"))
  assert held_switch["value"] == "꺼짐" and "8.1초 전" in held_switch["label"]
  assert {item["label"].split(" (", 1)[0]: item["value"] for item in second_climate["items"]}["배터리 히터 전력"] == "0.00 kW"
  data["boot_ns"] += 601_000_000_000
  long_gap = readings(status.snapshot(details=True))
  assert long_gap["배터리 잔량"]["value"] == "72.5%"
  assert long_gap["최고 배터리 온도"]["value"] == "32.0 °C"
  assert "최근 값" in long_gap["배터리 잔량"]["label"]
  assert long_gap["최저 배터리 온도"]["value"] == "0.0 °C"  # valid zero update survives
  status.close()


def test_can_display_cache_is_cleared_when_vehicle_identity_changes():
  data = base()
  instances = []
  def factory():
    instances.append(FakeBatteryPublisher())
    return instances[-1]
  status = StatusReader(lambda: data, battery_factory=factory)
  status.snapshot(details=True)
  data["car_params"].carFingerprint = "KIA_EV6"
  assert status.snapshot(details=True)["groups"] == []
  data["car_params"].carFingerprint = "KIA_PV5"
  second = status.snapshot(details=True)
  values = {item["label"].split(" (", 1)[0]: item["value"] for group in second["groups"]
            if group["title"] == "배터리·충전" for item in group["items"]}
  assert values["배터리 잔량"] == "72.5%"  # new fresh read, not the prior vehicle cache
  status.close()


def test_climate_cache_is_retained_for_same_identity_when_status_becomes_unavailable():
  data = base()
  status = StatusReader(lambda: data, battery_factory=FakeBatteryPublisher)
  first = status.snapshot(details=True)
  assert any(group["title"] == "공조·열관리" for group in first["groups"])
  data["services"] = {}
  data["car_params"] = None
  fallback = status.snapshot(details=True)
  climate = next(group for group in fallback["groups"] if group["title"] == "공조·열관리")
  values = {item["label"].split(" (", 1)[0]: item["value"] for item in climate["items"]}
  assert values["배터리 히터 전력"] == "0.00 kW"
  assert values["컴프레서 원시 카운트"] == "4007"
  status.close()


def test_car_display_values_hold_on_partial_sample_and_missing_status_never_admits_park():
  data = base()
  status = reader(data)
  initial = status.snapshot()
  data["services"]["carState"] = event(SimpleNamespace(gearShifter="park", vEgo=0.0))
  partial = status.snapshot()
  vehicle = next(group for group in partial["groups"] if group["title"] == "차량")
  values = {item["label"].split(" (", 1)[0]: item["value"] for item in vehicle["items"]}
  assert values["운전석 문"] == "닫힘" and values["안전벨트"] == "착용"
  data["services"] = {}
  data["car_params"] = None
  unavailable = status.snapshot(details=True)
  assert unavailable["mode"] == "unavailable" and unavailable["parked"] is False
  vehicle = next(group for group in unavailable["groups"] if group["title"] == "차량")
  values = {item["label"].split(" (", 1)[0]: item["value"] for item in vehicle["items"]}
  assert values["운전석 문"] == "닫힘" and values["안전벨트"] == "착용"
  data["now_ns"] += 601_000_000_000
  data["boot_ns"] += 601_000_000_000
  long_gap = status.snapshot()
  vehicle = next(group for group in long_gap["groups"] if group["title"] == "차량")
  values = {item["label"].split(" (", 1)[0]: item for item in vehicle["items"]}
  assert values["운전석 문"]["value"] == "닫힘"
  assert "최근 값" in values["운전석 문"]["label"]
  status.close()


def test_unverified_identity_cannot_reuse_park_witness_or_refresh_can():
  data = base()
  instances = []
  def factory():
    instances.append(FakeBatteryPublisher())
    return instances[-1]
  status = StatusReader(lambda: data, battery_factory=factory)
  assert status.snapshot(details=True)["parked"] is True
  calls = instances[0].calls
  data["car_params"] = None
  data["services"]["deviceState"]["data"].pv5ParkOffroad = False
  denied = status.snapshot(details=True)
  assert denied["mode"] == "unavailable" and denied["parked"] is False
  assert instances[0].calls == calls
  status.close()


def test_invalid_car_can_fields_do_not_replace_last_valid_display_values():
  data = base()
  status = reader(data)
  status.snapshot()
  car = data["services"]["carState"]["data"]
  car.doorOpen = True
  car.canValid = False
  result = status.snapshot()
  vehicle = next(group for group in result["groups"] if group["title"] == "차량")
  values = {item["label"].split(" (", 1)[0]: item["value"] for item in vehicle["items"]}
  assert values["운전석 문"] == "닫힘"
  assert result["parked"] is False
  status.close()


def test_vehicle_display_adds_parking_brake_and_only_positive_decoded_tpms():
  data = base()
  car = data["services"]["carState"]["data"]
  car.parkingBrake = True
  car.tpms = SimpleNamespace(fl=35.2, fr=0.0, rl=33.6, rr=34.1)
  result = reader(data).snapshot()
  vehicle = next(group for group in result["groups"] if group["title"] == "차량")
  values = {item["label"]: item["value"] for item in vehicle["items"]}
  assert values["주차 브레이크"] == "체결"
  tpms = next(group for group in result["groups"] if group["title"] == "타이어 공기압")
  pressures = {item["label"].split(" (", 1)[0]: item["value"] for item in tpms["items"]}
  assert pressures["앞 왼쪽"] == "35 psi"
  assert pressures["앞 오른쪽"] is None
