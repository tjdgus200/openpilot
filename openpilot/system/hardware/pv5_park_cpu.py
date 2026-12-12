"""Small, fail-closed policy helpers for temporary PV5 Park View CPU wake."""

def is_pv5_carparams(cp):
  return (cp.brand == "hyundai" and cp.carFingerprint == "KIA_PV5" and not cp.notCar)


def park_cpu_hardware_supported(tici, device_type):
  return tici and device_type in ("tici", "tizi")


def park_view_cpu_eligible(*, tici, pv5, ignition, started, parked_offroad, wake_pending, thermal_status, red_status):
  """Require supported PV5 operation and a live normal or parked session."""
  return (tici and pv5 and ignition and (started or parked_offroad) and not wake_pending
          and thermal_status < red_status)


def park_idle_cpu_candidate(*, tici, pv5, ignition, started, parked_offroad, wake_pending, thermal_status,
                            red_status, screen_asleep, lease_lens):
  return (tici and pv5 and ignition and parked_offroad and not started and not wake_pending
          and thermal_status < red_status and screen_asleep and lease_lens is None)


def driver_view_active(eligible, lease_lens):
  return bool(eligible and lease_lens == "driver")


def park_idle_cpu_ready(*, candidate, driver_view_enabled, taking_snapshot, carrot_vision_active,
                        manager_fresh, active_camera_or_model):
  """Finish the expensive activity checks only after cheap Park gates pass."""
  return (candidate and not driver_view_enabled and not taking_snapshot and not carrot_vision_active
          and manager_fresh and not active_camera_or_model)


def park_cpu_mode_request(current_mode, *, view_active, idle_eligible, hot_deep_park_hold, should_pwrsave):
  """Choose CPU-only mode; preserve existing deep-Park idle through thermal lease rejection."""
  if view_active:
    return "normal"
  if idle_eligible or (current_mode == "idle" and hot_deep_park_hold):
    return "idle"
  return "save" if should_pwrsave else "normal"
