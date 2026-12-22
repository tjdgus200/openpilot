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


# Every listed owner must be in the supervisor report. A missing entry cannot
# attest that its old camera, model mapping or control writer has exited.
PARK_QUIET_PROCESSES = frozenset((
  'card', 'controlsd', 'selfdrived', 'camerad', 'webcamerad', 'modeld', 'dmonitoringmodeld', 'signalcolord',
  'encoderd', 'stream_encoderd', 'carrot_vision_encoderd', 'carrot_webrtcd', 'xiaoge_data',
))


def park_workers_stopped(manager):
  if manager.pv5ParkTelemetryOnly:
    return False
  stopped = set()
  for process in manager.processes:
    if process.name in PARK_QUIET_PROCESSES:
      if process.name in stopped or process.running or process.shouldBeRunning:
        return False
      stopped.add(process.name)
  return stopped == PARK_QUIET_PROCESSES


def apply_park_cpu_mode(hardware, current, requested):
  """Only hardwared changes core state. Never report a partial restore as normal."""
  if requested == 'idle':
    if current in ('idle', 'idle_fallback'):
      return current
    if current == 'normal':
      if not hardware.park_cores.supported():
        return 'idle_fallback'  # Unsupported topology, no new writes.
      try:
        if hardware.park_cores.available() and hardware.offline_park_cores():
          return 'idle'
      except (ValueError, OSError):
        pass
      current = 'restore'
  if current in ('idle', 'restore'):
    try:
      if hardware.resume_park_cores():
        return 'idle_fallback' if requested == 'idle' else 'normal'
    except (ValueError, OSError):
      pass
    return 'restore'
  return requested


def park_camera_ready(supported, parked_offroad, lens, mode):
  # A manager poll may observe a new lens request before hardwared does.
  # Require an explicit awake observation before starting the selected camera.
  return parked_offroad and mode == 'normal' and (not supported or lens is not None)
