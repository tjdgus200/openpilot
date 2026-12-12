"""StatusReader tests use capnp-like objects (not just plain dictionaries)."""
from types import SimpleNamespace

from openpilot.system.parkview.status import StatusReader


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


def test_realistic_deep_park_needs_no_running_stack_or_carparams_stream():
  data = base(deep=True, car=False, cp=False, device_started=False)
  assert reader(data).snapshot()["mode"] == "low_power"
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
  data["services"]["carState"]["data"] = SimpleNamespace(gearShifter="park", vEgo=10.0)
  result = reader(data).snapshot()
  vehicle = next(group for group in result["groups"] if group["title"] == "차량")
  values = {item["label"]: item["value"] for item in vehicle["items"]}
  assert values["속도"] == "36 km/h"
  assert values["문"] is None and values["안전벨트"] is None


class FakeBatteryPublisher:
  def __init__(self):
    self.calls = 0
    self.closes = 0
    self.sweeps = SimpleNamespace(voltage_sample=(4000, BOOT / 1e9 - 0.2), current_sample=(-75, BOOT / 1e9 - 0.2))

  def parked_can(self, now, *, clock):
    self.calls += 1
    return {"sampled_at": now,
            "can_estimates": {"can_soc_235_percent": {"value": 72.5, "age_s": 0.2},
                              "can_pack_power_kw": {"value": -3.0, "age_s": 0.2}},
            "fields": {"max_temp_c": {"value": 32.0, "age_s": 0.4},
                       "min_temp_c": {"value": 27.0, "age_s": 0.4},
                       "coolant_inlet_c": {"value": 25.0, "age_s": 0.4}},
            "can_thermal_estimates": {"pack_heater_kw_est": {"value": 0.0, "age_s": 0.2}}}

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
  assert instances[0].calls == 1
  data["services"]["carState"] = event(SimpleNamespace(gearShifter="drive", vEgo=1.0, vEgoRaw=1.0,
                                                        canValid=True, canTimeout=False, standstill=False,
                                                        gasPressed=False))
  exited = status.snapshot(details=True)
  assert exited["parked"] is False
  assert instances[0].calls == 1
  status.close()
