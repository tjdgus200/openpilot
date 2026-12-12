"""Fail-closed Park View CPU policy checks without device sysfs access."""
import ast
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[3]


def load_function(path, name, scope):
  tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
  function = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == name)
  exec(compile(ast.Module(body=[function], type_ignores=[]), path, "exec"), scope)
  return scope[name]


def test_eligibility_requires_tici_pv5_active_session_and_healthy_thermal_state():
  eligible = load_function("openpilot/system/hardware/pv5_park_cpu.py", "park_view_cpu_eligible", {})
  args = dict(tici=True, pv5=True, ignition=True, started=False, parked_offroad=True,
              wake_pending=False, thermal_status=1, red_status=2)
  assert eligible(**args)
  for key, value in (("tici", False), ("pv5", False), ("ignition", False),
                     ("parked_offroad", False), ("wake_pending", True), ("thermal_status", 2)):
    changed = dict(args, **{key: value})
    assert not eligible(**changed), key


def test_carparams_gate_requires_exact_hyundai_pv5_and_not_notcar():
  is_pv5 = load_function("openpilot/system/hardware/pv5_park_cpu.py", "is_pv5_carparams", {})
  assert is_pv5(SimpleNamespace(brand="hyundai", carFingerprint="KIA_PV5", notCar=False))
  assert not is_pv5(SimpleNamespace(brand="hyundai", carFingerprint="KIA_PV5", notCar=True))
  assert not is_pv5(SimpleNamespace(brand="hyundai", carFingerprint="OTHER", notCar=False))
  assert not is_pv5(SimpleNamespace(brand="other", carFingerprint="KIA_PV5", notCar=False))


def test_cpu_policy_is_limited_to_c3_c3x_hardware_types():
  supported = load_function("openpilot/system/hardware/pv5_park_cpu.py", "park_cpu_hardware_supported", {})
  assert supported(True, "tici")
  assert supported(True, "tizi")
  assert not supported(True, "mici")
  assert not supported(False, "tici")


def test_cpu_device_type_gate_accepts_real_device_state_c3x_and_rejects_mici():
  from openpilot.cereal import log
  supported = load_function("openpilot/system/hardware/pv5_park_cpu.py", "park_cpu_hardware_supported", {})
  state = log.DeviceState.new_message()
  state.deviceType = "tizi"
  assert supported(True, state.deviceType)
  state.deviceType = "mici"
  assert not supported(True, state.deviceType)


def test_driver_flag_is_lens_specific_and_requires_eligibility():
  active = load_function("openpilot/system/hardware/pv5_park_cpu.py", "driver_view_active", {})
  assert active(True, "driver")
  assert not active(True, "road")
  assert not active(False, "driver")


def test_park_idle_policy_is_deep_park_only_and_fails_closed_for_activity_or_heat():
  candidate = load_function("openpilot/system/hardware/pv5_park_cpu.py", "park_idle_cpu_candidate", {})
  args = dict(tici=True, pv5=True, ignition=True, started=False, parked_offroad=True, wake_pending=False,
              thermal_status=1, red_status=2, screen_asleep=True, lease_lens=None,
              driver_view_enabled=False, taking_snapshot=False, carrot_vision_active=False,
              manager_fresh=True, active_camera_or_model=False)
  assert candidate(**{key: value for key, value in args.items()
                      if key not in {"driver_view_enabled", "taking_snapshot", "carrot_vision_active",
                                     "manager_fresh", "active_camera_or_model"}})
  ready = load_function("openpilot/system/hardware/pv5_park_cpu.py", "park_idle_cpu_ready", {})
  assert ready(candidate=True, driver_view_enabled=False, taking_snapshot=False, carrot_vision_active=False,
               manager_fresh=True, active_camera_or_model=False)
  for key, value in (("tici", False), ("pv5", False), ("ignition", False), ("started", True),
                     ("parked_offroad", False), ("wake_pending", True), ("thermal_status", 2),
                     ("screen_asleep", False), ("lease_lens", "wide")):
    changed = dict(args, **{key: value})
    assert not candidate(**{k: v for k, v in changed.items()
                           if k not in {"driver_view_enabled", "taking_snapshot", "carrot_vision_active",
                                        "manager_fresh", "active_camera_or_model"}}), key
  for key, value in (("driver_view_enabled", True), ("taking_snapshot", True),
                     ("carrot_vision_active", True), ("manager_fresh", False),
                     ("active_camera_or_model", True)):
    ready_args = dict(candidate=True, driver_view_enabled=False, taking_snapshot=False, carrot_vision_active=False,
                      manager_fresh=True, active_camera_or_model=False)
    assert not ready(**dict(ready_args, **{key: value})), key


def test_hot_view_rejection_keeps_deep_park_idle_until_real_exit():
  request = load_function("openpilot/system/hardware/pv5_park_cpu.py", "park_cpu_mode_request", {})
  view_eligible = load_function("openpilot/system/hardware/pv5_park_cpu.py", "park_view_cpu_eligible", {})
  cold_idle = request("normal", view_active=False, idle_eligible=True, hot_deep_park_hold=False,
                      should_pwrsave=False)
  assert cold_idle == "idle"
  hot_view = view_eligible(tici=True, pv5=True, ignition=True, started=False, parked_offroad=True,
                           wake_pending=False, thermal_status=2, red_status=2)
  assert not hot_view  # Thermal red rejects the live camera lease.
  hot_idle = request(cold_idle, view_active=hot_view, idle_eligible=False, hot_deep_park_hold=True,
                     should_pwrsave=False)
  assert hot_idle == "idle"
  exited = request(hot_idle, view_active=False, idle_eligible=False, hot_deep_park_hold=False,
                   should_pwrsave=False)
  assert exited == "normal"
  incidental_load = request("idle", view_active=False, idle_eligible=False, hot_deep_park_hold=False,
                            should_pwrsave=False)
  assert incidental_load == "normal"


def test_cpu_only_policy_keeps_capped_existing_cpu_settings_without_other_policy_writes():
  writes = []
  set_cpu_power_save = load_function("openpilot/system/hardware/tici/hardware.py", "set_cpu_power_save", {
    "sudo_write": lambda value, path: writes.append((value, path)),
  })
  hardware = SimpleNamespace()
  set_cpu_power_save(hardware, False)
  assert all(("1", f"/sys/devices/system/cpu/cpu{core}/online") in writes for core in range(4, 8))
  assert ("performance", "/sys/devices/system/cpu/cpufreq/policy0/scaling_governor") in writes
  assert ("1689600", "/sys/devices/system/cpu/cpufreq/policy4/scaling_max_freq") in writes
  assert not any("kgsl" in path or "amplifier" in path for _, path in writes)

  writes.clear()
  set_cpu_power_save(hardware, True)
  assert all(("0", f"/sys/devices/system/cpu/cpu{core}/online") in writes for core in range(4, 8))
  assert ("ondemand", "/sys/devices/system/cpu/cpufreq/policy0/scaling_governor") in writes
  assert not any(path.endswith("/scaling_max_freq") for _, path in writes)


def test_park_idle_uses_online_cores_and_ondemand_or_falls_back_to_normal():
  writes, state = [], {"available": "performance powersave ondemand", "online": "1", "governor": "ondemand"}
  def sudo_read(path):
    if path.endswith("scaling_available_governors"):
      return state["available"]
    if path.endswith("/online"):
      return state["online"]
    if path.endswith("scaling_governor"):
      return state["governor"]
    return ""
  def sudo_write(value, path):
    writes.append((value, path))
    if path.endswith("scaling_governor"):
      state["governor"] = value
  set_cpu_power_save = load_function("openpilot/system/hardware/tici/hardware.py", "set_cpu_power_save", {
    "sudo_write": sudo_write,
  })
  set_cpu_park_idle = load_function("openpilot/system/hardware/tici/hardware.py", "set_cpu_park_idle", {
    "sudo_read": sudo_read, "sudo_write": sudo_write,
  })
  hardware = SimpleNamespace(set_cpu_power_save=lambda enabled: set_cpu_power_save(hardware, enabled))
  assert set_cpu_park_idle(hardware, True)
  assert all(("1", f"/sys/devices/system/cpu/cpu{core}/online") in writes for core in range(4, 8))
  assert all(("ondemand", f"/sys/devices/system/cpu/cpufreq/policy{n}/scaling_governor") in writes
             for n in ("0", "4"))
  assert not any("scaling_max_freq" in path for _, path in writes)

  writes.clear()
  state["available"] = "performance powersave"
  assert not set_cpu_park_idle(hardware, True)
  assert all(("1", f"/sys/devices/system/cpu/cpu{core}/online") in writes for core in range(4, 8))
  assert all(("performance", f"/sys/devices/system/cpu/cpufreq/policy{n}/scaling_governor") in writes
             for n in ("0", "4"))
