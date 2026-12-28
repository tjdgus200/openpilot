#!/usr/bin/env python3
from __future__ import annotations

import datetime
import importlib
import os
import signal
import sys
import time
import traceback

# multiprocessing spawn executes this script under __mp_main__ before loading
# the importable worker target. Do not construct another process registry or
# import registration, update, device setup and manager-only clients there.
if __name__ != '__mp_main__':
  from openpilot.cereal import log
  import openpilot.cereal.messaging as messaging
  import openpilot.system.sentry as sentry
  from openpilot.common.utils import atomic_write
  from openpilot.common.basedir import BASEDIR
  from openpilot.common.params import Params, ParamKeyFlag
  from openpilot.common.atc_params import migrate_atc_params
  from openpilot.common.lateral_geometry_params import migrate_lateral_geometry_params
  from openpilot.common.pv5_steer_recovery_params import migrate_recovery_mode
  from openpilot.common.stopping_params import get_stopping_speed
  from openpilot.common.repo_update import release_boot_lock
  from openpilot.common.text_window import TextWindow
  from openpilot.system.hardware import AGNOS, HARDWARE
  from openpilot.system.loggerd.boot_cleanup import clear_recording_locks
  from openpilot.system.manager.camera_config import configure_wide_camera
  from openpilot.system.manager.internal_model_prep import InternalModelPrep
  from openpilot.selfdrive.monitoring.config import configure_monitoring
  from openpilot.system.manager.helpers import unblock_stdout, write_onroad_params, save_bootlog
  from openpilot.system.manager.park_telemetry import (PARK_CAMERA_BUFFER_CONSUMERS, PARK_DASHBOARD_STOP, PARK_TELEMETRY_STOP,
                                                       ParkDriveWake, ParkInferenceHandoff, ParkTelemetry)
  from openpilot.system.manager.park_view import ParkViewAdmission
  from openpilot.system.manager.park_memory import ParkMemoryEvidence
  from openpilot.system.parkview.admission import ParkViewAdmissionLease
  from openpilot.system.parkview.camera import camera_lease_lens, clear_camera_lease
  from openpilot.system.parkview.config import configured as park_view_configured
  from openpilot.system.manager.process import PythonProcess, ensure_running
  from openpilot.system.manager.process_config import managed_processes
  from openpilot.system.manager.pv5_build_recovery import pv5_build_recovery_enabled
  from openpilot.system.manager.pv5_jetlink import configure_jetlink
  from openpilot.system.manager.update_status import UpdateStatus
  from openpilot.system.manager.xiaoge_startup import XiaogeStartupGate
  from openpilot.system.athena.registration import register, UNREGISTERED_DONGLE_ID
  from openpilot.common.swaglog import cloudlog, add_file_handler
  from openpilot.system.version import get_build_metadata
  from openpilot.system.hardware.hw import Paths

def set_default_params():
  params = Params()
  for k in params.all_keys():
    default_value = params.get_default_value(k)
    if default_value is not None:
      params.put(k, default_value)
      print(f"SetToDefault[{k}]={default_value}")

def get_default_params_key():
  return Params().all_keys()
  #default_params = get_default_params()
  #all_keys = [key for key, _ in default_params]
  #return all_keys


def write_supported_cars_files() -> None:
  params_path = Params().get_param_path()
  for brand, filename in (
    ("hyundai", "SupportedCars"),
    ("gm", "SupportedCars_gm"),
    ("toyota", "SupportedCars_toyota"),
    ("mazda", "SupportedCars_mazda"),
    ("ford", "SupportedCars_ford"),
    ("volkswagen", "SupportedCars_vw"),
    ("tesla", "SupportedCars_tesla"),
  ):
    try:
      values = importlib.import_module(f"opendbc.car.{brand}.values")
      cars = sorted(doc.name for platform in values.CAR for doc in platform.config.car_docs)
      with open(os.path.join(params_path, filename), "w") as f:
        f.write("\n".join(cars))
        if cars:
          f.write("\n")
    except Exception:
      cloudlog.exception(f"failed to write {filename} from opendbc.car.{brand}.values")

def manager_init() -> UpdateStatus:
  save_bootlog()

  build_metadata = get_build_metadata()
  update_status = UpdateStatus(BASEDIR)

  params = Params()
  params.clear_all(ParamKeyFlag.CLEAR_ON_MANAGER_START)
  params.clear_all(ParamKeyFlag.CLEAR_ON_ONROAD_TRANSITION)
  params.clear_all(ParamKeyFlag.CLEAR_ON_OFFROAD_TRANSITION)
  params.clear_all(ParamKeyFlag.CLEAR_ON_IGNITION_ON)
  Params('/dev/shm/params').remove('NavDestinationTemporary')
  if build_metadata.release_channel:
    params.clear_all(ParamKeyFlag.DEVELOPMENT_ONLY)

  if params.get_bool("RecordFrontLock"):
    params.put_bool("RecordFront", True)

  configure_monitoring(params)
  migrate_atc_params(params)
  migrate_lateral_geometry_params(params)
  migrate_recovery_mode(params)

  # set unset params to their default value
  for k in params.all_keys():
    default_value = params.get_default_value(k)
    if default_value is not None and params.get(k) is None:
      params.put(k, default_value)

  get_stopping_speed(params, blocking=True)
  configure_wide_camera(params)

  # Freeze before the first Python pre-import, including forked workers.
  from openpilot.common.pv5_rust_status import configure
  configure(params)
  configure_jetlink(params, managed_processes.get('jetlinkd'), HARDWARE.get_device_type())

  # Create folders needed for msgq
  try:
    os.mkdir(Paths.shm_path())
  except FileExistsError:
    pass
  except PermissionError:
    print(f"WARNING: failed to make {Paths.shm_path()}")

  # set params
  serial = HARDWARE.get_serial()
  params.put("Version", build_metadata.openpilot.version)
  params.put("GitCommit", build_metadata.openpilot.git_commit)
  params.put("GitCommitDate", build_metadata.openpilot.git_commit_date)
  params.put("GitBranch", build_metadata.channel)
  params.put("GitRemote", build_metadata.openpilot.git_origin)
  params.put_bool("IsTestedBranch", build_metadata.tested_channel)
  params.put_bool("IsReleaseBranch", build_metadata.release_channel)
  params.put("HardwareSerial", serial)

  # set dongle id
  reg_res = register(show_spinner=True)
  if reg_res:
    dongle_id = reg_res
  else:
    raise Exception(f"Registration failed for device {serial}")
  os.environ['DONGLE_ID'] = dongle_id  # Needed for swaglog
  os.environ['GIT_ORIGIN'] = build_metadata.openpilot.git_normalized_origin # Needed for swaglog
  os.environ['GIT_BRANCH'] = build_metadata.channel # Needed for swaglog
  os.environ['GIT_COMMIT'] = build_metadata.openpilot.git_commit # Needed for swaglog

  if not build_metadata.openpilot.is_dirty:
    os.environ['CLEAN'] = '1'

  # init logging
  sentry.init(sentry.SentryProject.SELFDRIVE)
  cloudlog.bind_global(dongle_id=dongle_id,
                       version=build_metadata.openpilot.version,
                       origin=build_metadata.openpilot.git_normalized_origin,
                       branch=build_metadata.channel,
                       commit=build_metadata.openpilot.git_commit,
                       dirty=build_metadata.openpilot.is_dirty,
                       device=HARDWARE.get_device_type())

  # preimport all processes
  for p in managed_processes.values():
    p.prepare()

  return update_status


def manager_cleanup() -> None:
  park_view = managed_processes.get('pv5_park_view')
  had_park_view = park_view is not None and park_view.proc is not None
  if park_view is not None and park_view.enabled:
    ParkViewAdmissionLease().revoke()
  # send signals to kill all procs
  for p in managed_processes.values():
    p.stop(block=False)

  # ensure all are killed
  for p in managed_processes.values():
    p.stop(block=True)
  if had_park_view:
    clear_camera_lease()

  cloudlog.info("everything is dead")


def clear_ignition_on_params(params: Params) -> None:
  # dm2d can have a session-disable write queued in Params' async writer. Stop
  # it first so an old-session write cannot land after the ignition reset.
  managed_processes["dmonitoringd"].stop(block=True)
  params.clear_all(ParamKeyFlag.CLEAR_ON_IGNITION_ON)


def _park_camera_device_fresh(device_valid, device_log_ns, now_ns):
  return device_valid and 0 < device_log_ns <= now_ns and now_ns - device_log_ns < 1_500_000_000


def park_camera_admitted(device, device_valid, device_log_ns, now_ns, started, telemetry_only, lens):
  device_fresh = _park_camera_device_fresh(device_valid, device_log_ns, now_ns)
  return (not started and device_fresh and device.pv5ParkOffroad and not device.pv5ParkWakePending
          and getattr(device, 'pv5ParkCameraReady', False)
          and not telemetry_only and lens in ('road', 'wide', 'driver'))


def park_camera_lease_keeps_full_profile(device, device_valid, device_log_ns, now_ns, started, telemetry_only, lens):
  """Keep normal road streams available for an active viewer during Park telemetry-only."""
  device_fresh = _park_camera_device_fresh(device_valid, device_log_ns, now_ns)
  return (started and device.started and device_fresh and telemetry_only and not device.pv5ParkOffroad
          and not device.pv5ParkWakePending and lens in ('road', 'wide', 'driver'))


def park_camera_retain_full_profile(selfdrived_alive, camerad_alive, camerad_shutting_down, camerad_cmdline):
  """Retain only a healthy, already-running normal profile during stack teardown."""
  return (selfdrived_alive and camerad_alive and not camerad_shutting_down
          and camerad_cmdline == ['./camerad'])


def _park_camera_not_run(base_not_run, parked_offroad, telemetry_only, park_camera_lens, retain_full_camera,
                         keep_full_telemetry_camera):
  """Append local park stops without deleting caller gates such as BLOCK."""
  not_run = list(base_not_run)
  if parked_offroad:
    keep_camera = park_camera_lens is not None or retain_full_camera
    not_run.extend(name for name in PARK_TELEMETRY_STOP if name != 'camerad' or not keep_camera)
    not_run.extend(PARK_DASHBOARD_STOP)
  elif telemetry_only:
    not_run.extend(name for name in PARK_TELEMETRY_STOP
                   if name != 'camerad' or not keep_full_telemetry_camera)
  return not_run


PARK_CAMERA_RETRY_COOLDOWN_NS = 30_000_000_000
PARK_CAMERA_MEMORY_LIMIT_PERCENT = 90


def park_camera_memory_pressured(device, device_valid, device_log_ns, now_ns):
  """Use only the already-admitted fresh DeviceState sample for parked starts."""
  return (_park_camera_device_fresh(device_valid, device_log_ns, now_ns)
          and device.memoryUsagePercent > PARK_CAMERA_MEMORY_LIMIT_PERCENT)


def park_camera_consumers_stopping(not_run):
  # These consumers can keep imported camera buffers alive after camerad exits.
  # Check children already scheduled to stop, including on their first stop tick.
  for name in PARK_CAMERA_BUFFER_CONSUMERS:
    if name in not_run:
      process = managed_processes.get(name)
      if process is not None and process.proc is not None and process.proc.exitcode is None:
        return True
  return False


class ParkCameraRetryGate:
  """Throttle only unexpected camera exits during an admitted parked camera lease."""
  def __init__(self, cooldown_ns=PARK_CAMERA_RETRY_COOLDOWN_NS):
    self.cooldown_ns = cooldown_ns
    self._retry_after_ns = 0

  def defer(self, process, now_ns):
    proc = process.proc
    if proc is not None:
      if not process.shutting_down and proc.exitcode is not None:
        # ensure_running reaps this exited child in the same supervision tick.
        self._retry_after_ns = now_ns + self.cooldown_ns
        return True
      # A running camera may have recovered during the cooldown; never kill it
      # just to honor a delay intended only for cold starts.
      return False
    return now_ns < self._retry_after_ns


def _park_camera_cmdline(lens):
  if lens is None:
    return ['./camerad']
  if lens not in ('road', 'wide', 'driver'):
    raise ValueError(f'invalid Park View camera lens: {lens!r}')
  return ['./camerad', '--park-view', lens]


def _reconcile_park_camera_profile(lens):
  """Switch camerad profiles only after the previous child has exited."""
  process = managed_processes['camerad']
  cmdline = _park_camera_cmdline(lens)
  if process.cmdline == cmdline:
    return

  if process.proc is not None:
    process.stop(block=False)
  # Set argv immediately after requesting shutdown. If the old child exits
  # between this point and ensure_running's reap, the replacement must still
  # use the selected profile. NativeProcess.start will not overlap a live child.
  process.cmdline = cmdline


def ensure_running_with_park_camera(started, params, CP, not_run, retain_running, park_camera_lens=None,
                                    retain_full_camera=False, only_if_running=(), park_view_allowed=False):
  """Apply a Park View profile while preserving manager enable and block gates."""
  _reconcile_park_camera_profile(park_camera_lens)
  retain_running = tuple(retain_running) + (('camerad',) if retain_full_camera else ())
  extra_running = ('camerad',) if park_camera_lens is not None else ()
  if park_view_allowed:
    extra_running += ('pv5_park_view',)
  conditional = {'only_if_running': only_if_running} if only_if_running else {}
  return ensure_running(managed_processes.values(), started, params=params, CP=CP, not_run=not_run,
                        retain_running=retain_running, extra_running=extra_running,
                        **conditional)


def read_rss_kb(pid: int) -> int:
  try:
    with open(f"/proc/{pid}/status") as f:
      for line in f:
        if line.startswith("VmRSS:"):
          return int(line.split()[1])  # kB
  except Exception:
    pass
  return 0

def manager_thread(update_status: UpdateStatus, internal_prep=None) -> None:
  cloudlog.bind(daemon="manager")
  cloudlog.info("manager start")
  cloudlog.info({"environ": os.environ})

  params = Params()

  ignore: list[str] = []
  if params.get("DongleId") in (None, UNREGISTERED_DONGLE_ID):
    ignore += ["manage_athenad", "uploader"]
  if os.getenv("NOBOARD") is not None:
    ignore.append("pandad")
  ignore += [x for x in os.getenv("BLOCK", "").split(",") if len(x) > 0]

  if params.get_bool("HardwareC3xLite"):
    ignore += ["micd", "soundd", "loggerd"]
    params.put_bool("RecordAudio", False)

  sm = messaging.SubMaster(['deviceState', 'carParams', 'pandaStates', 'selfdriveState', 'modelV2',
                            'carState', 'carControl', 'parkedDashcamState'], poll='deviceState')
  pm = messaging.PubMaster(['managerState'])
  xiaoge_startup = XiaogeStartupGate()
  park_telemetry = ParkTelemetry()
  handoff = ParkInferenceHandoff()
  drive_wake = ParkDriveWake()
  park_memory = ParkMemoryEvidence(cloudlog.event)
  park_camera_retry = ParkCameraRetryGate()
  park_view = managed_processes.get('pv5_park_view')
  supervise_park_view = park_view is not None and park_view.enabled and park_view.name not in ignore
  view_admission = ParkViewAdmission()
  view_lease = ParkViewAdmissionLease() if park_view is not None and park_view.enabled else None
  if view_lease is not None:
    view_lease.revoke()

  write_onroad_params(False, params)
  ensure_running(managed_processes.values(), False, params=params, CP=sm['carParams'], not_run=ignore)

  # The UI is supervised before any optional Crumbly download or QCOM build.
  if internal_prep is not None:
    internal_prep.arm()
  print_timer = 0

  started_prev = False
  ignition_prev = False
  supervised_at = 0.0
  park_view_ready = False
  park_view_retiring = False

  while True:
    watch_park_view = (park_view_retiring or (supervise_park_view and park_view.proc is not None)
                       or (view_lease is not None and view_lease.deadline is not None))
    sm.update(100 if park_telemetry.watching or watch_park_view or view_admission.watching else 1000)
    now_ns = time.monotonic_ns()
    now = now_ns / 1e9
    if park_view_retiring and (park_view.proc is None or park_view.proc.exitcode is not None):
      if park_view.proc is not None:
        park_view.stop(block=False)
      # The old child could have replaced the camera lease after the first
      # unlink but before SIGKILL took effect. It can no longer recreate it.
      clear_camera_lease()
      park_view_retiring = False
    park_view_live = (supervise_park_view and park_view.proc is not None
                      and park_view.proc.exitcode is None and not park_view.shutting_down)
    supervise_due = sm.updated['deviceState'] or now - supervised_at >= 1.0
    device = sm['deviceState']
    device_valid = sm.valid['deviceState']
    device_log_ns = sm.logMonoTime['deviceState']
    memory_pressured = supervise_park_view and park_camera_memory_pressured(device, device_valid, device_log_ns, now_ns)
    started = device.started
    parked_offroad = not started and (device.pv5ParkOffroad or device.pv5ParkWakePending)
    was_park_telemetry = park_telemetry.active
    telemetry_only = park_telemetry.update(sm, params, now_ns)
    parked = parked_offroad or telemetry_only
    if (supervise_due or telemetry_only != was_park_telemetry) and _park_camera_device_fresh(device_valid, device_log_ns, now_ns):
      park_memory.observe(managed_processes, now_ns, device_log_ns, started=started, parked_offroad=parked_offroad,
                          telemetry_only=telemetry_only, wake_preparing=drive_wake.preparing,
                          memory_usage_percent=device.memoryUsagePercent)
    park_view_allowed = False
    view_deferred = False
    if supervise_park_view and (view_admission.watching or watch_park_view or supervise_due):
      # Observe P before enrollment, without adding any subscribers. Recheck
      # owner configuration on maturity, normal supervision or an active grant.
      deadline = view_admission.update(sm, now_ns)
      if deadline is not None:
        # The independent viewer and low-power dwell can mature in either order.
        view_deferred = handoff.defer_view(managed_processes, parked, park_telemetry.watching, device_log_ns, now_ns)
        if parked:
          view_deferred |= park_camera_consumers_stopping(PARK_TELEMETRY_STOP)
      if (not park_view_retiring and deadline is not None and (park_view_live or not (memory_pressured or view_deferred))
          and (not park_view_ready or watch_park_view or supervise_due) and park_view_configured()):
        park_view_allowed = view_lease.publish(deadline)
      park_view_ready = deadline is not None
      had_view_lease = view_lease.deadline is not None
      if not park_view_allowed and had_view_lease:
        view_lease.revoke()
      if not park_view_allowed and had_view_lease and not park_view_live:
        # A service that exited before the poll can still have left a lease.
        clear_camera_lease()
    park_view_revoked = park_view_live and not park_view_allowed
    # Wake supervision for an initial grant. An already granted viewer that
    # exited unexpectedly must wait for the regular process supervision tick.
    park_view_new_grant = park_view_allowed and not watch_park_view
    if park_view_revoked:
      # SIGKILL releases the viewer's sockets and in-process workers even if
      # JPEG encoding, status reads or audio teardown are blocked.
      park_view.stop(block=False)
      clear_camera_lease()
      park_view_retiring = park_view.proc is not None
    if internal_prep is not None and internal_prep.armed:
      park_view_busy = park_view_live or park_view_retiring
      internal_prep.update(sm, now_ns, park_view_busy or was_park_telemetry)
    # Observe the parked lease faster than deviceState, while keeping regular
    # supervision and publication on the existing deviceState cadence.
    if not supervise_due and telemetry_only == was_park_telemetry and not park_view_revoked and not park_view_new_grant:
      continue
    supervised_at = now
    if park_view_allowed and not park_view_live:
      # Revoke an earlier child's camera lease before admitting a replacement.
      clear_camera_lease()

    requested_camera_lens = (camera_lease_lens()
                             if park_view_live and park_view_allowed and (parked_offroad or telemetry_only) else None)
    park_camera_lens = None
    if parked_offroad and requested_camera_lens is not None:
      if park_camera_admitted(device, sm.valid['deviceState'], sm.logMonoTime['deviceState'], now_ns,
                              started, telemetry_only, requested_camera_lens):
        park_camera_lens = requested_camera_lens
    keep_full_telemetry_camera = False
    if telemetry_only and requested_camera_lens is not None:
      keep_full_telemetry_camera = park_camera_lease_keeps_full_profile(
        device, sm.valid['deviceState'], sm.logMonoTime['deviceState'], now_ns, started, telemetry_only,
        requested_camera_lens)
    retain_full_camera = False
    if park_camera_lens is not None:
      # Process-state reads stay inside an already admitted deep-Park lease.
      selfdrived = managed_processes.get('selfdrived')
      selfdrived_alive = selfdrived is not None and selfdrived.proc is not None and selfdrived.proc.is_alive()
      if selfdrived_alive:
        camerad = managed_processes['camerad']
        camerad_alive = camerad.proc is not None and camerad.proc.is_alive()
        retain_full_camera = park_camera_retain_full_profile(
          selfdrived_alive, camerad_alive, camerad.shutting_down, camerad.cmdline)
        # Even without a retainable camera, don't cold-start a selected-only
        # profile under the outgoing selfdrived process. It will be reconsidered
        # on the next normal supervision cycle after that process exits.
        park_camera_lens = None
    entering_park_offroad = parked_offroad and started_prev

    if started and not started_prev:
      params.clear_all(ParamKeyFlag.CLEAR_ON_ONROAD_TRANSITION)
    elif not started and started_prev:
      params.clear_all(ParamKeyFlag.CLEAR_ON_OFFROAD_TRANSITION)
      Params('/dev/shm/params').remove('NavDestinationTemporary')

    ignition = any(ps.ignitionLine or ps.ignitionCan for ps in sm['pandaStates'] if ps.pandaType != log.PandaState.PandaType.unknown)
    if ignition and not ignition_prev:
      clear_ignition_on_params(params)

    # update onroad params, which drives pandad's safety setter thread
    if started != started_prev:
      write_onroad_params(started, params)

    started_prev = started
    ignition_prev = ignition

    xiaoge_ready = xiaoge_startup.update(started, sm, sm['carParams'], params.get_bool('ControlsReady'), now)
    base_not_run = ignore if xiaoge_ready else [*ignore, 'xiaoge_data']
    if parked_offroad:
      # Ignition is still on. Keep optional driving/media tasks and unattended
      # updates stopped. The existing driver monitor retains its lockout state.
      if entering_park_offroad:
        for process in managed_processes.values():
          if isinstance(process, PythonProcess) and process.proc is not None:
            # Keep the existing fresh-interpreter policy for retained owners
            # without tagging a later unrelated crash as a cold Park return.
            retiring = (process.name in PARK_TELEMETRY_STOP or process.name in PARK_DASHBOARD_STOP
                        or process.name in ('card', 'controlsd', 'selfdrived', 'sensord', 'soundd',
                                            'calibrationd', 'torqued', 'paramsd', 'lagd', 'ubloxd', 'pigeond'))
            process.spawn_on_next_start(park_wake=retiring)
    if parked_offroad or telemetry_only:
      not_run = _park_camera_not_run(base_not_run, parked_offroad, telemetry_only, park_camera_lens,
                                     retain_full_camera, keep_full_telemetry_camera)
    else:
      not_run = base_not_run
    park_camera_requested = (park_camera_lens is not None or retain_full_camera
                             or keep_full_telemetry_camera)
    park_camera_blocked_by_existing_gate = 'camerad' in not_run
    # Keep an existing viewer available for status, even when allocations for
    # a replacement viewer or an optional camera restart must wait.
    only_if_running = ('pv5_park_view',) if park_view_allowed and (memory_pressured or view_deferred) else ()
    memory_ready = (handoff.cold and _park_camera_device_fresh(device_valid, device_log_ns, now_ns)
                    and 0 < device.memoryUsagePercent <= PARK_CAMERA_MEMORY_LIMIT_PERCENT)
    # A shift during inference teardown also needs a staged wake, even if
    # hardwared has not yet completed the dashboard transition.
    wake_hold = drive_wake.update(sm, parked, now_ns)
    only_if_running += wake_hold
    only_if_running += drive_wake.optional_hold(sm, parked, now_ns, wake_hold)
    only_if_running += handoff.supervise(managed_processes, parked, started, park_view_retiring, memory_ready,
                                         device_log_ns, now_ns, defer_dm='dmonitoringmodeld' in wake_hold)
    if park_camera_requested and not park_camera_blocked_by_existing_gate:
      camera_process = managed_processes['camerad']
      if memory_pressured or park_camera_consumers_stopping(not_run):
        # Applied after reaping. This also covers a child exit or profile change
        # between sampling pressure and deciding which processes to start.
        only_if_running += ('camerad',)
      if park_camera_retry.defer(camera_process, now_ns) and 'camerad' not in not_run:
        not_run.append('camerad')
    if telemetry_only and not parked_offroad:
      if not was_park_telemetry:
        # A cold wake happens after the manager's IPC threads are live.
        for process in managed_processes.values():
          if process.name in PARK_TELEMETRY_STOP and isinstance(process, PythonProcess):
            process.spawn_on_next_start(park_wake=True)
    # The local exception still respects p.enabled and not_run (including BLOCK).
    desired = ensure_running_with_park_camera(started, params, sm['carParams'], not_run,
                                              ('dmonitoringd',) if parked_offroad else (), park_camera_lens,
                                              retain_full_camera=retain_full_camera,
                                              only_if_running=only_if_running, park_view_allowed=park_view_allowed)

    running = ' '.join("{}{}\u001b[0m".format("\u001b[32m" if p.proc.is_alive() else "\u001b[31m", p.name)
                       for p in managed_processes.values() if p.proc)
    print_timer = (print_timer + 1)%10
    if print_timer == 0:
      print(running)
    cloudlog.debug(running)

    # send managerState
    # A rapid OFF/ON can still be reaping an old child that is wanted again.
    # Publish the actual PID/running state, but do not call this transition
    # healthy until the old child exits and its replacement starts.
    msg = messaging.new_message('managerState', valid=not any(p.shutting_down for p in desired))
    msg.managerState.processes = [p.get_process_state_msg() for p in managed_processes.values()]
    msg.managerState.pv5ParkTelemetryOnly = telemetry_only
    msg.managerState.pv5ParkDrivePreparing = drive_wake.preparing
    # Check in the normal-priority manager, never in the 100 Hz control loop.
    msg.managerState.rebootRequired = update_status.update(now)
    pm.send('managerState', msg)

    # kick AGNOS power monitoring watchdog
    try:
      if sm.all_checks(['deviceState']):
        with atomic_write("/var/tmp/power_watchdog", "w", overwrite=True) as f:
          f.write(str(time.monotonic()))
    except Exception:
      pass

    # Exit main loop when uninstall/shutdown/reboot is needed
    shutdown = False
    for param in ("DoUninstall", "DoShutdown", "DoReboot"):
      if params.get_bool(param):
        shutdown = True
        params.put("LastManagerExitReason", f"{param} {datetime.datetime.now()}")
        cloudlog.warning(f"Shutting down manager - {param} set")

    if shutdown:
      break

def main() -> None:
  try:
    update_status = manager_init()
    write_supported_cars_files()
    # Run under the startup lock, before any managed worker can start.
    if AGNOS and os.getenv("PREPAREONLY") is None and pv5_build_recovery_enabled():
      try:
        cleared = clear_recording_locks(Paths.log_root(), Paths.shm_path())
        if cleared:
          cloudlog.info(f"Cleared {cleared} stale recording locks")
      except OSError:
        cloudlog.exception("Could not clear stale recording locks")
  finally:
    release_boot_lock()

  if os.getenv("PREPAREONLY") is not None:
    return

  # SystemExit on sigterm
  signal.signal(signal.SIGTERM, lambda signum, frame: sys.exit(1))

  internal_prep = InternalModelPrep()
  try:
    manager_thread(update_status, internal_prep)
  except Exception:
    traceback.print_exc()
    sentry.capture_exception()
    # The launcher only takes over with a recovery screen on a failed exit.
    raise
  finally:
    internal_prep.close()
    manager_cleanup()

  params = Params()
  if params.get_bool("DoUninstall"):
    cloudlog.warning("uninstalling")
    HARDWARE.uninstall()
  elif params.get_bool("DoReboot"):
    cloudlog.warning("reboot")
    HARDWARE.reboot()
  elif params.get_bool("DoShutdown"):
    cloudlog.warning("shutdown")
    HARDWARE.shutdown()


if __name__ == "__main__":
  unblock_stdout()

  try:
    main()
  except KeyboardInterrupt:
    print("got CTRL-C, exiting")
  except Exception:
    add_file_handler(cloudlog)
    cloudlog.exception("Manager failed to start")

    try:
      managed_processes['ui'].stop()
    except Exception:
      pass

    # Show last 3 lines of traceback
    error = traceback.format_exc(-3)
    error = "Manager failed to start\n\n" + error
    if os.getenv("CARROT_STARTUP_RECOVERY") != "1":
      with TextWindow(error) as t:
        t.wait_for_exit()

    raise

  # manual exit because we are forked
  sys.exit(0)
