from openpilot.selfdrive.selfdrived.vehicle_faults import VehicleFaultMonitor
#!/usr/bin/env python3
import os
import time
import threading

import openpilot.cereal.messaging as messaging

from openpilot.cereal import car, log
from msgq.visionipc import VisionIpcClient, VisionStreamType


from openpilot.common.params import Params
from openpilot.common.impact_dashcam import ImpactDashcam
from openpilot.common import pv5_parked_dashcam
from openpilot.common.pv5_park_ssh import registration_deadline
from openpilot.common.realtime import config_realtime_process, Priority, Ratekeeper, DT_CTRL
from openpilot.common.swaglog import cloudlog
from openpilot.common.runtime_diagnostics import communication_snapshot
from openpilot.common.gps import get_gps_location_service

from openpilot.selfdrive.car.car_specific import CarSpecificEvents
from openpilot.selfdrive.locationd.helpers import PoseCalibrator, Pose
from openpilot.selfdrive.selfdrived.camera_config import get_camera_packets
from openpilot.selfdrive.selfdrived.events import Events, ET, EmptyAlert
from openpilot.selfdrive.selfdrived.helpers import ExcessiveActuationCheck
from openpilot.selfdrive.selfdrived.state import StateMachine
from openpilot.selfdrive.selfdrived.impact_detector import ImpactDetector
from openpilot.selfdrive.selfdrived.pv5_lane_change_alert import (
  ACTIVE_EVENT, LANE_CHANGE_EVENTS, apply_lane_change_popup, can_play_lane_change_chime, carried_lane_change_wait_direction,
  LaneChangeCompleteNotice, completion_lateral_only,
)
from openpilot.selfdrive.selfdrived.pv5_lane_change_chime import LaneChangeChime, intersection_direction
from openpilot.selfdrive.controls.lib.radar_only_warning import RadarOnlyWarning
from openpilot.selfdrive.controls.lib.pv5_lead_departure_notice import Pv5LeadDepartureNotice
from openpilot.selfdrive.selfdrived.pv5_lane_startup import LaneStartupCheck
from openpilot.selfdrive.selfdrived.pv5_steering_risk import SteeringRisk
from opendbc.car.hyundai.values import CarControllerParams as HyundaiControllerParams
from opendbc.car.hyundai.scc_decel import eligible as scc_decel_eligible
from openpilot.common.pv5_scc_warning import SccWarning
from openpilot.common.pv5_lane_departure_alert import (
  MODEL_LDW_ALERT, OEM_LDW_ALERT, OEM_LDW_TITLES, OEM_LDW_MAX_AGE_NS,
  OEM_LDW_BSD_CRITICAL_ALERT, OEM_LDW_BSD_CRITICAL_TITLES, OEM_LDW_BSD_CRITICAL_REASON,
)
from openpilot.common.pv5_oem_bsd import boot_time_ns, oem_bsd_remaining_ns
from openpilot.common.pv5_torque import pv5_uses_angle_pid
from opendbc.car.hyundai.collision_warning import OffCruiseWarning
from openpilot.selfdrive.carrot.radar_motion.timing import front_radar_distance_delay_s
from openpilot.selfdrive.selfdrived.alertmanager import AlertManager, set_offroad_alert
from openpilot.selfdrive.controls.lib.cutin_alert import (
  CutinAlertCandidate,
  CutinAlertTracker,
  promoted_cutin_candidates,
)

from openpilot.system.hardware import HARDWARE
from openpilot.system.version import get_build_metadata

REPLAY = "REPLAY" in os.environ
SIMULATION = "SIMULATION" in os.environ
TESTING_CLOSET = "TESTING_CLOSET" in os.environ

LONGITUDINAL_PERSONALITY_MAP = {v: k for k, v in log.LongitudinalPersonality.schema.enumerants.items()}

ThermalStatus = log.DeviceState.ThermalStatus
State = log.SelfdriveState.OpenpilotState
PandaType = log.PandaState.PandaType
LaneChangeState = log.LaneChangeState
LaneChangeDirection = log.LaneChangeDirection
EventName = log.OnroadEvent.EventName
ButtonType = car.CarState.ButtonEvent.Type
SafetyModel = car.CarParams.SafetyModel
AlertLevel = log.DriverMonitoringState.AlertLevel
MonitoringPolicy = log.DriverMonitoringState.MonitoringPolicy

IGNORED_SAFETY_MODES = (SafetyModel.silent, SafetyModel.noOutput)


class SelfdriveD:
  pv5_scc_supported = False
  scc_warning = None
  lane_change_complete = None

  def __init__(self, CP=None):
    self.params = Params()
    self.impact_dashcam = ImpactDashcam(self.params, Params("/dev/shm/params"))
    self.impact_detector = ImpactDetector()

    # Ensure the current branch is cached, otherwise the first cycle lags
    get_build_metadata()

    if CP is None:
      cloudlog.info("selfdrived is waiting for CarParams")
      self.CP = messaging.log_from_bytes(self.params.get("CarParams", block=True), car.CarParams)
      cloudlog.info("selfdrived got CarParams")
    else:
      self.CP = CP

    self.parked_dashcam = None
    self.parked_dashcam_enabled = False
    self.parked_telemetry_only_enabled = False
    self.parked_registration_deadline = 0
    if pv5_parked_dashcam.supported_for(self.CP, REPLAY or SIMULATION):
      self.parked_dashcam_enabled = pv5_parked_dashcam.setting_enabled(self.params)
      self.parked_telemetry_only_enabled = self.params.get_bool(pv5_parked_dashcam.TELEMETRY_ONLY_PARAM)
      start_after = time.monotonic_ns() if self.parked_dashcam_enabled else 0
      self.parked_dashcam = pv5_parked_dashcam.ParkedDashcamRequest(start_after=start_after)
    self.car_events = CarSpecificEvents(self.CP)
    self.pv5_scc_supported = scc_decel_eligible(self.CP)
    self.scc_warning = SccWarning() if self.pv5_scc_supported else None
    self.pose_calibrator = PoseCalibrator()
    self.calibrated_pose: Pose | None = None
    self.excessive_actuation_check = ExcessiveActuationCheck()
    self.excessive_actuation = self.params.get("Offroad_ExcessiveActuation") is not None

    if self.CP.brand == 'hyundai' and self.CP.carFingerprint == 'KIA_PV5' and not self.CP.notCar:
      # Load model contracts before carState starts queuing. Read the fault live in update_events.
      from openpilot.selfdrive.modeld.jetlink.link import fault_active  # noqa: F401

    # Setup sockets
    self.pm = messaging.PubMaster(['selfdriveState', 'onroadEvents'])

    self.gps_location_service = get_gps_location_service(self.params)
    self.gps_packets = [self.gps_location_service]
    self.sensor_packets = ["accelerometer", "gyroscope"]
    self.use_wide_camera = bool(self.params.get("UseWideCamera", return_default=True))
    self.require_dual_road_cameras = pv5_parked_dashcam.requires_dual_road_cameras(self.CP, self.use_wide_camera, REPLAY or SIMULATION)
    self.camera_packets = get_camera_packets(self.use_wide_camera)

    # TODO: de-couple selfdrived with card/conflate on carState without introducing controls mismatches
    self.car_state_sock = messaging.sub_sock('carState', timeout=20)

    # Optional advisory input must not become a controls-readiness dependency.
    ignore = self.sensor_packets + self.gps_packets + ['alertDebug', 'liveTracks']
    # PV5 angle control with PID/default tuning never consumes live torque estimates.
    # Use the static controller contract, not the estimator's runtime useParams/valid
    # flags: missing or invalid estimates must still block torque-controlled cars.
    if pv5_uses_angle_pid(self.CP):
      ignore += ['liveTorqueParameters']
    if SIMULATION:
      ignore += ['driverCameraState', 'managerState']
    if self.CP.notCar or SIMULATION:
      ignore += ['driverMonitoringState']

    if REPLAY:
      # no vipc in replay will make them ignored anyways
      ignore += ['roadCameraState']
      if self.use_wide_camera:
        ignore += ['wideRoadCameraState']
    parked_status = ['parkedDashcamState'] if self.parked_dashcam is not None else []
    self.pv5_oem_ldw_supported = self.CP.brand == 'hyundai' and self.CP.carFingerprint == 'KIA_PV5' and not self.CP.notCar
    turn_nav = ['navInstructionCarrot'] if self.pv5_oem_ldw_supported and not self.CP.passive else []
    ignore += parked_status + turn_nav  # Optional status cannot become a core readiness dependency.
    self.sm = messaging.SubMaster(['deviceState', 'pandaStates', 'peripheralState', 'modelV2', 'liveCalibration',
                                   'carOutput', 'driverMonitoringState', 'longitudinalPlan', 'livePose', # 'liveDelay',
                                   'managerState', 'liveParameters', 'radarState', 'liveTracks', 'liveTorqueParameters',
                                   'carrotMan',
                                   'controlsState', 'carControl', 'driverAssistance', 'alertDebug', 'userBookmark', 'audioFeedback'] + \
                                   self.camera_packets + self.sensor_packets + self.gps_packets + parked_status + turn_nav,
                                  ignore_alive=ignore, ignore_avg_freq=ignore,
                                  ignore_valid=ignore, frequency=int(1/DT_CTRL))

    # read params
    self.is_metric = self.params.get_bool("IsMetric")
    self.is_ldw_enabled = self.params.get_bool("IsLdwEnabled")
    self.lane_change_chime = LaneChangeChime() if self.pv5_oem_ldw_supported and not self.CP.passive else None
    if self.lane_change_chime is not None and not (REPLAY or SIMULATION):
      self.lane_change_complete = LaneChangeCompleteNotice(time.monotonic_ns())
    self.oem_ldw_side = 0
    self.oem_ldw_episode = 0
    self.oem_ldw_escalated = False
    self.oem_ldw_bsd_side = 0
    self.oem_ldw_bsd_until = 0
    self.model_ldw_active = False
    self.model_ldw_overlap = False

    car_recognized = self.CP.brand != 'mock'

    # cleanup old params
    if not self.CP.alphaLongitudinalAvailable:
      self.params.remove("AlphaLongitudinalEnabled")
    if not self.CP.openpilotLongitudinalControl:
      self.params.remove("ExperimentalMode")

    self.CS_prev = car.CarState.new_message()
    self.AM = AlertManager()
    self.events = Events()

    self.initialized = False
    self.enabled = False
    self.active = False
    self.mismatch_counter = 0
    self.vehicle_fault_monitor = VehicleFaultMonitor(self.CP.carFingerprint)
    self.pv5_brake_entry_rejected = False
    self.cruise_mismatch_counter = 0
    self.last_steering_pressed_frame = 0
    self.distance_traveled = 0
    self.last_functional_fan_frame = 0
    self.events_prev = []
    self.logged_comm_issue = None
    self.not_running_prev = None
    self._manager_frame = -1
    self._not_running = set()
    self.experimental_mode = False
    self.personality = self.read_personality_param()
    self.recalibrating_seen = False
    self.dm_lockout_set = self.params.get_bool("DriverTooDistracted")
    self.cutin_audio_tracker = CutinAlertTracker()
    self.radar_only_warning = RadarOnlyWarning(front_radar_distance_delay_s(self.CP))
    self.pv5_lead_departure_notice = Pv5LeadDepartureNotice()
    self.pv5_lane_startup = (LaneStartupCheck() if self.CP.brand == 'hyundai' and self.CP.carFingerprint == 'KIA_PV5'
                             and not self.CP.notCar else None)
    self.pv5_steering_risk = (SteeringRisk(HyundaiControllerParams.ANGLE_LIMITS.STEER_ANGLE_MAX)
                              if self.pv5_oem_ldw_supported and not self.CP.passive and self.CP.steerControlType == 'angle' else None)
    self.car_state_time_s = 0.0
    self.car_state_mono_time = 0
    self.car_state_valid = False
    self.off_cruise_warning = OffCruiseWarning()
    self.dm_uncertain_alerted = False
    self.dm_disabled_prev = False
    self.update_reboot_alerted = False
    self.system_ready_alerted = False
    self.system_ready_since = None
    self.nnff_alerted = False
    self.big_model_loading = False
    self.big_model_active = False
    self.big_model_ready_t = 0.0
    self.model_startup_complete = False
    self.state_machine = StateMachine()
    self.rk = Ratekeeper(100, print_delay_threshold=None)

    self.atc_type_last = ""
    self.atc_turn_start = 0
    self.atc_turn_direction = LaneChangeDirection.none


    # some comma three with NVMe experience NVMe dropouts mid-drive that
    # cause loggerd to crash on write, so ignore it only on that platform
    self.ignored_processes = set()
    if HARDWARE.get_device_type() == 'tici' and os.path.exists('/dev/nvme0'):
      self.ignored_processes = {'loggerd', }

    # Determine startup event
    self.startup_event = EventName.startup #if build_metadata.openpilot.comma_remote and build_metadata.tested_channel else EventName.startupMaster
    if HARDWARE.get_device_type() == 'mici':
      self.startup_event = None
    if not car_recognized:
      self.startup_event = EventName.startupNoCar
    elif car_recognized and self.CP.passive:
      self.startup_event = EventName.startupNoControl
    elif self.CP.secOcRequired and not self.CP.secOcKeyAvailable:
      self.startup_event = EventName.startupNoSecOcKey

    if not car_recognized:
      self.events.add(EventName.carUnrecognized, static=True)
      set_offroad_alert("Offroad_CarUnrecognized", True)
    elif self.CP.passive:
      self.events.add(EventName.dashcamMode, static=True)

  def _big_model_settling(self) -> bool:
    """Allow modeld to settle after eGPU startup or runtime fallback."""
    loading = self.params.get_bool("UsbGpuLoading")
    active = self.params.get_bool("UsbGpuActive")

    if (self.big_model_loading and not loading) or (self.big_model_active and not active):
      self.big_model_ready_t = time.monotonic()

    self.big_model_loading = loading
    self.big_model_active = active
    return loading or time.monotonic() < self.big_model_ready_t + 5.0

  def _parked_camera_stop_expected(self, CS) -> bool:
    if self.parked_dashcam is None or not self.parked_dashcam_enabled:
      return False
    sm = self.sm
    requested = self.parked_dashcam.requested
    if not requested and (not self.parked_telemetry_only_enabled or sm['deviceState'].started):
      return False

    now = time.monotonic_ns()
    stamp = sm.logMonoTime['managerState']
    if not (sm.valid['managerState'] and 0 < stamp <= now < stamp + pv5_parked_dashcam.MANAGER_LEASE_NS):
      return False
    manager = sm['managerState']
    if requested != manager.pv5ParkTelemetryOnly:
      return False
    if not requested:
      # The Park request has cleared during offroad teardown. Only the outgoing
      # supervisor cycle may still see the intentionally stopped road cameras.
      if sm['deviceState'].pv5ParkWakePending or not pv5_parked_dashcam.offroad_park_requested(sm, now):
        return False
      worker = next((p for p in manager.processes if p.name == 'selfdrived'), None)
      camera = next((p for p in manager.processes if p.name == 'camerad'), None)
      if (worker is None or not worker.running or worker.shouldBeRunning
          or camera is None or camera.shouldBeRunning or camera.exitCode != 0):
        return False

    return (not self.enabled and not self.active and self.state_machine.state == State.disabled
            and pv5_parked_dashcam.telemetry_stationary(CS)
            and pv5_parked_dashcam.fresh(self.car_state_valid, self.car_state_mono_time, now)
            and pv5_parked_dashcam.fresh(sm.valid['carControl'], sm.logMonoTime['carControl'], now)
            and pv5_parked_dashcam.parked(CS, sm['carControl']))

  def _pandas_ready_for_brake_entry(self) -> bool:
    configs = self.CP.safetyConfigs
    pandas = self.sm['pandaStates']
    if not self.sm.all_checks(['pandaStates']) or len(pandas) < len(configs):
      return False

    has_controller = False
    for index, ps in enumerate(pandas):
      if index >= len(configs):
        if ps.safetyModel not in IGNORED_SAFETY_MODES:
          return False
        continue
      config = configs[index]
      if ps.safetyModel != config.safetyModel:
        return False
      if config.safetyModel in IGNORED_SAFETY_MODES:
        continue
      if (not ps.controlsAllowed or ps.safetyRxChecksInvalid or ps.safetyParam != config.safetyParam or
          ps.alternativeExperience != self.CP.alternativeExperience):
        return False
      has_controller = True
    return has_controller

  def _update_pv5_brake_engagement(self, CS):
    if self.CP.carFingerprint != 'KIA_PV5' or self.CP.notCar or self.CP.brand != 'hyundai':
      return
    if self.enabled or (CS.canValid and not CS.standstill):
      self.pv5_brake_entry_rejected = False
      return

    # Carrot soft hold may produce another enable edge on the brake-release sample.
    was_rejected = self.pv5_brake_entry_rejected
    if CS.canValid and not CS.brakePressed:
      self.pv5_brake_entry_rejected = False
    held = CS.canValid and CS.brakePressed
    if not (held or was_rejected) or not self.events.contains(ET.ENABLE) or self.events.contains(ET.NO_ENTRY):
      return

    # preEnabled already sets enabled=True. Check permission at admission only.
    if held:
      self.pv5_brake_entry_rejected = not self._pandas_ready_for_brake_entry()
      if not self.pv5_brake_entry_rejected:
        return
    self.events.add(EventName.pedalPressed)

  def update_pv5_lane_startup(self, CS):
    check = getattr(self, 'pv5_lane_startup', None)
    if check is None or check.done:
      return
    now = self.car_state_mono_time if REPLAY else time.monotonic_ns()
    boot = now if REPLAY else boot_time_ns()
    car_valid = pv5_parked_dashcam.fresh(self.car_state_valid, self.car_state_mono_time, now)
    model_valid = (self.sm.alive['modelV2'] and
                   pv5_parked_dashcam.fresh(self.sm.valid['modelV2'], self.sm.logMonoTime['modelV2'], now))
    if check.observe(boot, CS, self.sm['modelV2'], car_valid=car_valid, model_valid=model_valid):
      self.events.add(EventName.pv5LaneGeometryMismatch)

  def update_pv5_lead_departure_notice(self, CS):
    # Keep this isolated so test fixtures without the optional CarState feed
    # remain compatible; the notice has no control or planning consumers.
    tracker = getattr(self, 'pv5_lead_departure_notice', None)
    if tracker is None or not (self.CP.brand == 'hyundai' and self.CP.carFingerprint == 'KIA_PV5' and not self.CP.notCar):
      if tracker is not None:
        tracker.reset()
      return False

    now_mono_ns = self.car_state_mono_time if REPLAY else time.monotonic_ns()
    now_boot_ns = now_mono_ns if REPLAY else boot_time_ns()
    car_fresh = pv5_parked_dashcam.fresh(
      self.car_state_valid and CS.canValid and not CS.canTimeout, self.car_state_mono_time, now_mono_ns,
    )
    radar_valid = self.sm.valid.get('radarState', False) and self.sm.alive.get('radarState', False)
    radar_fresh = radar_valid and pv5_parked_dashcam.fresh(
      radar_valid, self.sm.logMonoTime['radarState'], now_mono_ns,
    )
    radar = self.sm['radarState']
    radar_errors = getattr(radar, 'radarErrors', None)
    radar_ok = radar_errors is not None and not any(
      getattr(radar_errors, name, False)
      for name in ('canError', 'radarFault', 'wrongConfig', 'radarUnavailableTemporary')
    )
    signal_notice_names = (EventName.trafficSignChanged, EventName.trafficSignGreen)
    duplicate_stop_notice = any(
      event in self.events.events or self.events.event_counters.get(event, 0) > 0
      for event in signal_notice_names
    )
    fired = tracker.update(
      now_boot_ns, now_mono_ns, self.sm.logMonoTime.get('radarState', 0), CS, radar,
      enabled=car_fresh and radar_fresh and radar_ok,
      duplicate_notice=duplicate_stop_notice,
    )
    if fired:
      self.events.add(EventName.pv5LeadDeparted)
    return fired

  def update_events(self, CS):
    """Compute onroadEvents from carState"""

    self.events.clear()
    pv5_park_shutdown = (self.CP.brand == 'hyundai' and self.CP.carFingerprint == 'KIA_PV5'
                         and not self.CP.notCar)
    from openpilot.selfdrive.modeld.jetlink.link import fault_active
    if fault_active():
      self.events.add(EventName.commIssue)

    if self.sm['controlsState'].lateralControlState.which() == 'debugState':
      self.events.add(EventName.joystickDebug)
      self.startup_event = None

    if self.sm.recv_frame['alertDebug'] > 0:
      self.events.add(EventName.longitudinalManeuver)
      self.startup_event = None

    # Add startup event
    if self.startup_event is not None:
      self.events.add(self.startup_event)
      self.startup_event = None

    # Don't add any more events if not initialized
    if not self.initialized:
      if pv5_park_shutdown:
        self.car_events.reset_park_cancel()
      self.events.add(EventName.selfdriveInitializing)
      return

    self.update_reboot_alert()

    # Check for user bookmark press (bookmark button or end of LKAS button feedback)
    if self.sm.updated['userBookmark']:
      self.events.add(EventName.userBookmark)

    if self.sm.updated['audioFeedback']:
      self.events.add(EventName.audioFeedback)

    # Don't add any more events while in dashcam mode
    if self.CP.passive:
      if pv5_park_shutdown:
        self.car_events.reset_park_cancel()
      return

    if self.pv5_scc_supported:
      scc_output = self.sm['carOutput'].actuatorsOutput
      now_ns = int(self.car_state_time_s * 1e9) if REPLAY else time.monotonic_ns()
      if self.scc_warning is None:
        self.scc_warning = SccWarning()
      cue = self.scc_warning.update(self.CP, CS, scc_output, self.sm.logMonoTime['carOutput'], now_ns,
                                    enabled=self.enabled, output_valid=self.sm.valid['carOutput'],
                                    radar=self.sm['radarState'], radar_stamp=self.sm.logMonoTime['radarState'],
                                    radar_valid=self.sm.valid['radarState'])
      if cue.level:
        event = EventName.pv5SccDecelInfo if cue.level == 1 else EventName.pv5SccDecel if cue.audible else EventName.pv5SccDecelSilent
        self.events.add(event)

    if self.pv5_scc_supported:
      # PERMANENT is display-only even while disabled; no engagement/actuator
      # flag or generic WARNING behavior changes. Existing FCW remains separate.
      warning_now_ns = self.car_state_mono_time if REPLAY else now_ns
      cue = self.off_cruise_warning.update(CS, self.car_state_mono_time, warning_now_ns,
                                           enabled=self.enabled, state_valid=self.car_state_valid)
      if cue.level:
        self.events.add(EventName.pv5CollisionRisk if cue.audible else EventName.pv5CollisionRiskSilent)

    cutin_enabled = self.enabled and self.sm.valid['radarState']
    cutin_candidates = tuple(
      CutinAlertCandidate(
        int(lead.radarTrackId),
        float(lead.dRel),
        float(lead.yRel),
        float(lead.vRel),
      )
      for lead in self.sm['radarState'].leadsCutIn
    ) if cutin_enabled else ()
    lead_two = self.sm['radarState'].leadTwo
    promoted_lead = CutinAlertCandidate(
      int(lead_two.radarTrackId),
      float(lead_two.dRel),
      float(lead_two.yRel),
      float(lead_two.vRel),
    ) if cutin_enabled and lead_two.status else None
    promoted_cutins = promoted_cutin_candidates(cutin_candidates, promoted_lead)
    cutin_alert = self.cutin_audio_tracker.update(promoted_cutins, cutin_enabled)
    if cutin_alert:
      self.events.add(EventName.radarCutin)

    if self.radar_only_warning.update_live(
      self.car_state_time_s if REPLAY else time.monotonic(), CS, self.sm,
      self.enabled and self.CP.openpilotLongitudinalControl,
    ):
      self.events.add(EventName.radarStationaryLead)

    # Block resume if cruise never previously enabled
    resume_pressed = any(be.type in (ButtonType.accelCruise, ButtonType.resumeCruise) for be in CS.buttonEvents)
    if not self.CP.pcmCruise and CS.vCruise > 250 and resume_pressed:
      self.events.add(EventName.resumeBlocked)

    # Handle DM
    dm_disabled = self.sm['driverMonitoringState'].dm2Disabled
    if dm_disabled and not self.dm_disabled_prev:
      set_offroad_alert("Offroad_DriverMonitoringUncertain", False)
      self.dm_uncertain_alerted = False
    self.dm_disabled_prev = dm_disabled
    if not self.CP.notCar and not dm_disabled:
      # Camera availability silently selects vision or interaction monitoring.
      # Actual attention warnings, lockout and service-health checks still apply.
      self.update_dm_lockout()
      # No entry conditions
      if self.sm['driverMonitoringState'].lockout or self.sm['driverMonitoringState'].alwaysOnLockout:
        self.events.add(EventName.tooDistracted)
      # Alerts
      vision_dm = self.sm['driverMonitoringState'].activePolicy == MonitoringPolicy.vision
      if self.sm['driverMonitoringState'].alertLevel == AlertLevel.one:
        self.events.add(EventName.driverDistracted1 if vision_dm else EventName.driverUnresponsive1)
      elif self.sm['driverMonitoringState'].alertLevel == AlertLevel.two:
        self.events.add(EventName.driverDistracted2 if vision_dm else EventName.driverUnresponsive2)
      elif self.sm['driverMonitoringState'].alertLevel == AlertLevel.three:
        self.events.add(EventName.driverDistracted3 if vision_dm else EventName.driverUnresponsive3)
      # Warn consistent DM uncertainty
      if self.sm['driverMonitoringState'].visionPolicyState.uncertainOffroadAlertPercent >= 100 and not self.dm_uncertain_alerted:
        set_offroad_alert("Offroad_DriverMonitoringUncertain", True)
        self.dm_uncertain_alerted = True

    self.events.add_from_msg(self.sm['longitudinalPlan'].events)  ## carrot

    if pv5_park_shutdown:
      SelfdriveD.update_pv5_lead_departure_notice(self, CS)
      SelfdriveD.update_pv5_lane_startup(self, CS)

    # Add car events, ignore if CAN isn't valid
    if pv5_park_shutdown:
      if CS.canValid:
        now_ns = self.car_state_mono_time if REPLAY else time.monotonic_ns()
        car_state_fresh = pv5_parked_dashcam.fresh(
          self.car_state_valid and not CS.canTimeout, self.car_state_mono_time, now_ns,
        )
        self.car_events.observe_park_cancel(CS, fresh=car_state_fresh,
                                            stamp_ns=self.car_state_mono_time, now_ns=now_ns)
      else:
        self.car_events.reset_park_cancel()
    if CS.canValid:
      car_events = self.car_events.update(CS, self.CS_prev, self.sm['carControl']).to_msg()
      self.events.add_from_msg(car_events)

      if self.CP.notCar:
        # wait for everything to init first
        if self.sm.frame > int(2. / DT_CTRL) and self.initialized:
          # body always wants to enable
          self.events.add(EventName.pcmEnable)

      # Disable on rising edge of accelerator or brake. Also disable on brake when speed > 0
      if (CS.gasPressed and not self.CS_prev.gasPressed and self.params.get_bool("DisengageOnAccelerator")) or \
        (CS.brakePressed and (not self.CS_prev.brakePressed or not CS.standstill)) or \
        (CS.regenBraking and (not self.CS_prev.regenBraking or not CS.standstill)):
        self.events.add(EventName.pedalPressed)

      if CS.latEnabled != self.CS_prev.latEnabled:
        self.events.add(EventName.audioPrompt)

    # Create events for temperature, disk space, and memory
    if self.sm['deviceState'].thermalStatus >= ThermalStatus.red:
      self.events.add(EventName.overheat)
    if self.sm['deviceState'].freeSpacePercent < 7 and not SIMULATION:
      self.events.add(EventName.outOfSpace)
    if self.sm['deviceState'].memoryUsagePercent > 90 and not SIMULATION:
      self.events.add(EventName.lowMemory)

    # Alert if fan isn't spinning for 5 seconds
    if self.sm['peripheralState'].pandaType != log.PandaState.PandaType.unknown:
      if self.sm['peripheralState'].fanSpeedRpm < 500 and self.sm['deviceState'].fanSpeedPercentDesired > 50:
        # allow enough time for the fan controller in the panda to recover from stalls
        if (self.sm.frame - self.last_functional_fan_frame) * DT_CTRL > 15.0:
          self.events.add(EventName.fanMalfunction)
      else:
        self.last_functional_fan_frame = self.sm.frame

    # Handle calibration status
    cal_status = self.sm['liveCalibration'].calStatus
    if cal_status != log.LiveCalibrationData.Status.calibrated:
      if cal_status == log.LiveCalibrationData.Status.uncalibrated:
        self.events.add(EventName.calibrationIncomplete)
      elif cal_status == log.LiveCalibrationData.Status.recalibrating:
        if not self.recalibrating_seen:
          set_offroad_alert("Offroad_Recalibration", True)
        self.recalibrating_seen = True
        self.events.add(EventName.calibrationRecalibrating)
      else:
        self.events.add(EventName.calibrationInvalid)

    self.update_lane_departure_events(CS)

    if self.sm.updated['liveCalibration']:
      self.pose_calibrator.feed_live_calib(self.sm['liveCalibration'])
    if self.sm.updated['livePose']:
      device_pose = Pose.from_live_pose(self.sm['livePose'])
      self.calibrated_pose = self.pose_calibrator.build_calibrated_pose(device_pose)

    if self.calibrated_pose is not None:
      excessive_actuation = self.excessive_actuation_check.update(self.sm, CS, self.calibrated_pose)
      if not self.excessive_actuation and excessive_actuation is not None:
        set_offroad_alert("Offroad_ExcessiveActuation", True, extra_text=str(excessive_actuation))
        self.excessive_actuation = True

    if self.excessive_actuation:
      self.events.add(EventName.excessiveActuation)
    # ******************************************************************************************

    self.update_atc_events()

    # Handle lane change
    if self.sm['modelV2'].meta.laneChangeState == LaneChangeState.preLaneChange:
      direction = self.sm['modelV2'].meta.laneChangeDirection
      if (CS.leftBlindspot and direction == LaneChangeDirection.left) or \
         (CS.rightBlindspot and direction == LaneChangeDirection.right):
        self.events.add(EventName.laneChangeBlocked)
      else:
        if direction == LaneChangeDirection.left:
          self.events.add(EventName.preLaneChangeLeft)
        else:
          self.events.add(EventName.preLaneChangeRight)
    elif self.sm['modelV2'].meta.laneChangeState in (LaneChangeState.laneChangeStarting,
                                                    LaneChangeState.laneChangeFinishing):
      self.events.add(EventName.laneChange)

    if self.vehicle_fault_monitor.update_pandas(
        self.sm['pandaStates'], self.sm.logMonoTime['pandaStates'] * 1e-9,
        valid=self.sm.all_checks(['pandaStates'])):
      self.events.add(EventName.pandaCanFault)
    self.vehicle_fault_monitor.add_front_events(CS, self.events)

    for i, pandaState in enumerate(self.sm['pandaStates']):
      # All pandas must match the list of safetyConfigs, and if outside this list, must be silent or noOutput
      if i < len(self.CP.safetyConfigs):
        safety_mismatch = pandaState.safetyModel != self.CP.safetyConfigs[i].safetyModel or \
                          pandaState.safetyParam != self.CP.safetyConfigs[i].safetyParam or \
                          pandaState.alternativeExperience != self.CP.alternativeExperience
      else:
        safety_mismatch = pandaState.safetyModel not in IGNORED_SAFETY_MODES
        safety_mismatch  = False #carrot

      # safety mismatch allows some time for pandad to set the safety mode and publish it back from panda
      if (safety_mismatch and self.sm.frame*DT_CTRL > 10.) or pandaState.safetyRxChecksInvalid or self.mismatch_counter >= 200:
        self.events.add(EventName.controlsMismatch)

      if log.PandaState.FaultType.relayMalfunction in pandaState.faults:
        self.events.add(EventName.relayMalfunction)

    # Handle HW and system malfunctions
    # Order is very intentional here. Be careful when modifying this.
    # All events here should at least have NO_ENTRY and SOFT_DISABLE.
    num_events = len(self.events)

    if self.sm.recv_frame['managerState'] != self._manager_frame:
      self._manager_frame = self.sm.recv_frame['managerState']
      self._not_running = {p.name for p in self.sm['managerState'].processes if not p.running and p.shouldBeRunning}
    not_running = self._not_running
    if self.sm.recv_frame['managerState'] and len(not_running):
      if not_running != self.not_running_prev:
        cloudlog.event("process_not_running", not_running=not_running, error=True)
      self.not_running_prev = not_running
    dm_fallback_processes = {'dmonitoringmodeld'} if (self.sm.all_checks(['driverMonitoringState']) and
                            (self.sm['driverMonitoringState'].cameraUnavailable or
                             self.sm['driverMonitoringState'].dm2Disabled)) else set()
    if self.sm.recv_frame['managerState'] and (not_running - self.ignored_processes - dm_fallback_processes):
      self.events.add(EventName.processNotRunning)
    else:
      if not SIMULATION and not self.rk.lagging and not self._parked_camera_stop_expected(CS):
        if not self.sm.all_alive(self.camera_packets):
          self.events.add(EventName.cameraMalfunction)
        elif not self.sm.all_freq_ok(self.camera_packets):
          self.events.add(EventName.cameraFrameRate)
    if not REPLAY and self.rk.lagging:
      self.events.add(EventName.selfdrivedLagging)
    big_model_settling = self._big_model_settling()
    pose = self.sm['livePose']
    radar_errors = self.sm['radarState'].radarErrors
    model_inputs_ready = (self.sm.all_checks(['modelV2', 'radarState', 'livePose', 'liveCalibration',
                                             'liveParameters', 'longitudinalPlan', 'driverAssistance']) and
                          pose.inputsOK and pose.sensorsOK and pose.posenetOK)
    if self.enabled or model_inputs_ready:
      self.model_startup_complete = True
    startup_fault = (radar_errors.canError or radar_errors.radarFault or radar_errors.wrongConfig or
                     radar_errors.radarUnavailableTemporary or
                     (self.sm.seen['livePose'] and (not pose.sensorsOK or not pose.posenetOK)))
    model_starting = big_model_settling and not self.model_startup_complete and not startup_fault
    if model_starting and not model_inputs_ready:
      # The first model output precedes readiness of its downstream services.
      # Keep engagement blocked while they settle, without calling this a radar fault.
      self.events.add(EventName.selfdriveInitializing)
    if not self.sm.valid['radarState']:
      if self.sm['radarState'].radarErrors.canError:
        self.events.add(EventName.canError)
      elif self.sm['radarState'].radarErrors.radarUnavailableTemporary:
        self.events.add(EventName.radarTempUnavailable)
      elif self.sm['radarState'].radarErrors.radarFault or self.sm['radarState'].radarErrors.wrongConfig:
        self.events.add(EventName.radarFault)
      elif model_starting:
        if EventName.selfdriveInitializing not in self.events.names:
          self.events.add(EventName.selfdriveInitializing)
      else:
        # Aggregate input validity is independent of decoded radar hardware errors.
        self.events.add(EventName.commIssue)
    if not self.sm.valid['pandaStates']:
      self.events.add(EventName.usbError)
    if CS.canTimeout:
      self.events.add(EventName.canBusMissing)
    elif not CS.canValid:
      self.events.add(EventName.canError)

    # generic catch-all. ideally, a more specific event should be added above instead
    has_disable_events = self.events.contains(ET.NO_ENTRY) and (self.events.contains(ET.SOFT_DISABLE) or self.events.contains(ET.IMMEDIATE_DISABLE))
    no_system_errors = (not has_disable_events) or (len(self.events) == num_events)
    if not self.sm.all_checks() and no_system_errors and not model_starting:
      if not self.sm.all_alive():
        self.events.add(EventName.commIssue)
      elif not self.sm.all_freq_ok():
        self.events.add(EventName.commIssueAvgFreq)
      else:
        self.events.add(EventName.commIssue)

      logs = {
        'invalid': [s for s, valid in self.sm.valid.items() if not valid],
        'not_alive': [s for s, alive in self.sm.alive.items() if not alive],
        'not_freq_ok': [s for s, freq_ok in self.sm.freq_ok.items() if not freq_ok],
      }
      if logs != self.logged_comm_issue:
        services = list(dict.fromkeys(logs['not_freq_ok'] + logs['not_alive'] + logs['invalid'] +
                                      ['modelV2', 'driverAssistance', 'longitudinalPlan']))
        cloudlog.event("commIssue", error=True, **logs, timing=communication_snapshot(self.sm, services))
        self.logged_comm_issue = logs
    else:
      self.logged_comm_issue = None

    if not self.CP.notCar:
      # Defaults before the first message must not hide the actual startup failure.
      if self.sm.seen['livePose'] and not self.sm['livePose'].posenetOK:
        self.events.add(EventName.posenetInvalid)
      if self.sm.seen['livePose'] and not self.sm['livePose'].inputsOK:
        if model_starting and self.sm['livePose'].sensorsOK and self.sm['livePose'].posenetOK:
          if EventName.selfdriveInitializing not in self.events.names:
            self.events.add(EventName.selfdriveInitializing)
        else:
          self.events.add(EventName.locationdTemporaryError)
      if (self.sm.seen['liveParameters'] and not self.sm['liveParameters'].valid and cal_status == log.LiveCalibrationData.Status.calibrated
          and not TESTING_CLOSET and (not SIMULATION or REPLAY)):
        self.events.add(EventName.paramsdTemporaryError)

    # conservative HW alert. if the data or frequency are off, locationd will throw an error
    if any((self.sm.frame - self.sm.recv_frame[s])*DT_CTRL > 10. for s in self.sensor_packets):
      self.events.add(EventName.sensorDataInvalid)

    if not REPLAY:
      # Check for mismatch between openpilot and car's PCM
      #cruise_mismatch = CS.cruiseState.enabled and (not self.enabled or not self.CP.pcmCruise)
      cruise_mismatch = CS.cruiseState.enabled and not self.enabled
      self.cruise_mismatch_counter = self.cruise_mismatch_counter + 1 if cruise_mismatch else 0
      if self.cruise_mismatch_counter > int(6. / DT_CTRL):
        self.events.add(EventName.cruiseMismatch)

    # Send a "steering required alert" if saturation count has reached the limit
    if CS.steeringPressed:
      self.last_steering_pressed_frame = self.sm.frame
    recent_steer_pressed = (self.sm.frame - self.last_steering_pressed_frame)*DT_CTRL < 2.0
    controlstate = self.sm['controlsState']
    lac = getattr(controlstate.lateralControlState, controlstate.lateralControlState.which())
    if lac.active and not recent_steer_pressed and not self.CP.notCar:
      clipped_speed = max(CS.vEgo, 0.3)
      actual_lateral_accel = controlstate.curvature * (clipped_speed**2)
      desired_lateral_accel = self.sm['modelV2'].action.desiredCurvature * (clipped_speed**2)
      undershooting = abs(desired_lateral_accel) / abs(1e-3 + actual_lateral_accel) > 1.2
      turning = abs(desired_lateral_accel) > 1.0
      # TODO: lac.saturated includes speed and other checks, should be pulled out
      if undershooting and turning and lac.saturated:
        self.events.add(EventName.steerSaturated)

    # Check for FCW
    stock_long_is_braking = self.enabled and not self.CP.openpilotLongitudinalControl and CS.aEgo < -1.25
    model_fcw = self.sm['modelV2'].meta.hardBrakePredicted and not CS.brakePressed and not stock_long_is_braking
    planner_fcw = self.sm['longitudinalPlan'].fcw and self.enabled
    if (planner_fcw or model_fcw) and not self.CP.notCar:
      self.events.add(EventName.fcw)

    # TODO: fix simulator
    if not SIMULATION or REPLAY:
      # Not show in first 1.5 km to allow for driving out of garage. This event shows after 5 minutes
      gps_ok = self.sm.recv_frame[self.gps_location_service] > 0 and (self.sm.frame - self.sm.recv_frame[self.gps_location_service]) * DT_CTRL < 2.0
      if not gps_ok and self.sm['livePose'].inputsOK and (self.distance_traveled > 1500):
        if self.distance_traveled < 1600:
          self.events.add(EventName.noGps)
      #if gps_ok:
      #  self.distance_traveled = 0
      self.distance_traveled += abs(CS.vEgo) * DT_CTRL

      if self.sm['modelV2'].frameDropPerc > 20:
        self.events.add(EventName.modeldLagging)
    # decrement personality on distance button press
    #if self.CP.openpilotLongitudinalControl:
    #  if any(not be.pressed and be.type == ButtonType.gapAdjustCruise for be in CS.buttonEvents):
    #    self.personality = (self.personality - 1) % 3
    #    self.params.put_nonblocking('LongitudinalPersonality', str(self.personality))
    #    self.events.add(EventName.personalityChanged)

  def update_dm_lockout(self):
    # One writer persists both lock and release from fresh DM output. Otherwise
    # restarting DM after a parked reset would reload the old saved lockout.
    if not self.sm.all_checks(['driverMonitoringState']):
      return
    age = time.monotonic() - self.sm.logMonoTime['driverMonitoringState'] / 1e9
    if not 0 <= age < 0.25:
      return
    locked = self.sm['driverMonitoringState'].lockout
    if locked != self.dm_lockout_set:
      self.params.put_bool("DriverTooDistracted", locked)
      self.dm_lockout_set = locked

  def update_reboot_alert(self):
    # One NNFF-style notice per onroad session, after startup alerts finish.
    # Use the manager's fixed startup identity across ignition cycles.
    if (not REPLAY and not SIMULATION and not self.update_reboot_alerted
        and self.sm.frame * DT_CTRL >= 15.0 and self.sm.all_checks(['managerState'])
        and self.sm['managerState'].rebootRequired):
      self.events.add(EventName.updateRebootRequired)
      self.update_reboot_alerted = True

  def data_sample(self):
    car_state = messaging.recv_one(self.car_state_sock)
    CS = car_state.carState if car_state else self.CS_prev
    if car_state is not None:
      self.car_state_time_s = car_state.logMonoTime * 1e-9
      self.car_state_mono_time = car_state.logMonoTime
      self.car_state_valid = car_state.valid

    self.sm.update(0)

    if not self.initialized:
      all_valid = CS.canValid and self.sm.all_checks()
      # Leave room for model startup; healthy services can finish sooner.
      timed_out = self.sm.frame * DT_CTRL > 10.
      if all_valid or timed_out or (SIMULATION and not REPLAY):
        if not self.require_dual_road_cameras:
          available_streams = VisionIpcClient.available_streams("camerad", block=False)
          if VisionStreamType.VISION_STREAM_ROAD not in available_streams:
            self.sm.ignore_alive.append('roadCameraState')
            self.sm.ignore_valid.append('roadCameraState')
          if self.use_wide_camera and VisionStreamType.VISION_STREAM_WIDE_ROAD not in available_streams:
            self.sm.ignore_alive.append('wideRoadCameraState')
            self.sm.ignore_valid.append('wideRoadCameraState')

        if REPLAY and any(ps.controlsAllowed for ps in self.sm['pandaStates']):
          self.state_machine.state = State.enabled

        self.initialized = True
        cloudlog.event(
          "selfdrived.initialized",
          dt=self.sm.frame*DT_CTRL,
          timeout=timed_out,
          canValid=CS.canValid,
          invalid=[s for s, valid in self.sm.valid.items() if not valid],
          not_alive=[s for s, alive in self.sm.alive.items() if not alive],
          not_freq_ok=[s for s, freq_ok in self.sm.freq_ok.items() if not freq_ok],
          error=True,
        )

    # When the panda and selfdrived do not agree on controls_allowed
    # we want to disengage openpilot. However the status from the panda goes through
    # another socket other than the CAN messages and one can arrive earlier than the other.
    # Therefore we allow a mismatch for two samples, then we trigger the disengagement.
    if not self.enabled:
      self.mismatch_counter = 0

    # All pandas not in silent mode must have controlsAllowed when openpilot is enabled
    if self.enabled and any(not ps.controlsAllowed for ps in self.sm['pandaStates']
           if ps.safetyModel not in IGNORED_SAFETY_MODES):
      self.mismatch_counter += 1

    return CS

  def update_system_ready_alert(self, CS):
    # Initialization can time out with unhealthy services. Require actual health
    # and engageability for half a second, then wait for existing alerts to clear.
    if self.system_ready_alerted or REPLAY or SIMULATION:
      return
    ready = (self.initialized and not self.CP.passive and self.sm['deviceState'].started
             and CS.canValid and not CS.canTimeout and self.sm.all_checks()
             and not self.events.contains(ET.NO_ENTRY))
    if not ready:
      self.system_ready_since = None
      return
    if self.system_ready_since is None:
      self.system_ready_since = self.sm.frame
    if (self.sm.frame - self.system_ready_since) * DT_CTRL < 0.5 or self.AM.current_alert is not EmptyAlert:
      return
    self.events.add(EventName.systemReady)
    self.update_alerts(CS)
    self.system_ready_alerted = True

  def update_nnff_alert(self, CS):
    # Retry after startup instead of losing the notice when initialization takes
    # longer than 5.5 seconds. Poll at 2 Hz, including a late model-name write.
    if self.nnff_alerted or self.sm.frame < 550 or self.sm.frame % 50:
      return
    if (not self.initialized or self.CP.passive or not self.sm['deviceState'].started
        or not CS.canValid or CS.canTimeout or not self.sm.all_checks()
        or self.events.contains(ET.NO_ENTRY) or self.AM.current_alert is not EmptyAlert):
      return
    if self.params.get("NNFFModelName") is None:
      return
    # Called after this frame's alert selection and readiness chime, so neither
    # an existing warning nor a new warning can consume the one-shot notice.
    self.events.add(EventName.torqueNNLoad)
    self.update_alerts(CS)
    self.nnff_alerted = True

  def update_impact_dashcam(self, CS):
    if REPLAY or SIMULATION or self.CP.notCar:
      return
    now = time.monotonic()
    trigger, quiet, accel = False, None, None
    if self.sm.updated['accelerometer']:
      sample = self.sm['accelerometer']
      pose = self.sm['livePose']
      calibration = self.sm['liveCalibration']
      valid = (self.sm.valid['accelerometer'] and self.sm.alive['accelerometer']
               and sample.which() == 'acceleration'
               and sample.source in (log.SensorEventData.SensorSource.lsm6ds3,
                                     log.SensorEventData.SensorSource.lsm6ds3trc)
               and self.sm.all_checks(['livePose', 'liveCalibration'])
               and pose.orientationNED.valid and pose.inputsOK and pose.sensorsOK
               and 0 <= now - pose.timestamp / 1e9 < 0.2
               and calibration.calStatus == log.LiveCalibrationData.Status.calibrated)
      orientation = [pose.orientationNED.x, pose.orientationNED.y, pose.orientationNED.z]
      trigger, quiet, accel = self.impact_detector.update(
        now=now, timestamp=sample.timestamp / 1e9,
        sensor=list(sample.acceleration.v) if sample.which() == 'acceleration' else [],
        orientation=orientation, calibration=list(calibration.rpyCalib), valid=valid)
    elif not self.sm.alive['accelerometer']:
      self.impact_detector.above = False
      quiet = False
    was_pending, was_committed = self.impact_dashcam.pending, self.impact_dashcam.committed
    try:
      self.impact_dashcam.update(now=now,
        allowed=self.initialized and not self.CP.passive and self.sm['deviceState'].started,
        trigger=trigger, quiet=quiet, details={'acceleration': accel, 'aEgo': CS.aEgo})
    except OSError:
      self.impact_dashcam.cancel()
      cloudlog.exception("Impact dashcam parameter write failed")
    if self.impact_dashcam.pending and not was_pending:
      cloudlog.warning(f"Impact suspected: acceleration={accel}, aEgo={CS.aEgo}")
    if self.impact_dashcam.committed and not was_committed:
      cloudlog.warning("Impact dashcam countdown completed; openpilot disabled, reboot requested")

  def update_lane_departure_events(self, CS):
    model_ldw = (self.is_ldw_enabled and self.sm.valid['driverAssistance'] and
                 (self.sm['driverAssistance'].leftLaneDeparture or self.sm['driverAssistance'].rightLaneDeparture))
    if model_ldw:
      self.events.add(EventName.ldw)
    if not self.pv5_oem_ldw_supported:
      return

    now = self.car_state_mono_time if REPLAY else time.monotonic_ns()
    fresh = pv5_parked_dashcam.fresh(self.car_state_valid and CS.canValid and not CS.canTimeout, self.car_state_mono_time, now)
    side = (int(CS.pv5OemLaneDepartureLeft) | (int(CS.pv5OemLaneDepartureRight) << 1)) if fresh else 0

    # The CAN parser's BSD timestamps use boot time and selfdriveState uses monotonic time.
    # Carry forward only the remaining validity duration in the consumer's clock.
    critical_side = 0
    critical_until = 0
    if side:
      left, right = oem_bsd_remaining_ns(CS, now if REPLAY else boot_time_ns())
      critical_side = side & ((1 if left else 0) | (2 if right else 0))
      if critical_side:
        remaining = max(left if critical_side & 1 else 0, right if critical_side & 2 else 0)
        critical_until = min(now + remaining, self.car_state_mono_time + OEM_LDW_MAX_AGE_NS)
    if self.oem_ldw_bsd_side and not critical_side:
      self.AM.alerts.pop(OEM_LDW_BSD_CRITICAL_ALERT, None)
    self.oem_ldw_bsd_side = critical_side
    self.oem_ldw_bsd_until = critical_until

    if side:
      if not self.oem_ldw_side:
        # A previously presented model LDW could already have played its prompt.
        model_entry = self.AM.alerts.get(MODEL_LDW_ALERT)
        model_already_covered = (not self.model_ldw_overlap and model_entry is not None and model_entry.active(self.sm.frame))
        self.oem_ldw_episode = 0 if model_already_covered else self.car_state_mono_time
      if critical_side:
        self.oem_ldw_episode = 0
        self.oem_ldw_escalated = True
        self.AM.alerts.pop(OEM_LDW_ALERT, None)
        self.events.add(EventName.pv5OemLaneDepartureBsd)
      else:
        self.events.add(EventName.pv5OemLaneDeparture)
    elif self.oem_ldw_side:
      self.AM.alerts.pop(OEM_LDW_ALERT, None)
      self.oem_ldw_episode = 0
      self.oem_ldw_escalated = False

    # If the model starts after the OEM cue, mute its copy of the tone while
    # retaining its original alert event, visualAlert and alert-manager duration.
    if critical_side:
      self.model_ldw_overlap = True
    elif model_ldw and not self.model_ldw_active:
      self.model_ldw_overlap = self.oem_ldw_escalated or bool(side and self.oem_ldw_side and self.oem_ldw_episode)
    self.model_ldw_active = model_ldw
    self.oem_ldw_side = side

  def apply_oem_ldw_alert(self, ss):
    ss.pv5OemLaneDepartureEpisode = self.oem_ldw_episode
    ss.pv5OemLdwBsdUntil = self.oem_ldw_bsd_until
    if ss.alertType == OEM_LDW_BSD_CRITICAL_ALERT:
      ss.alertText1 = OEM_LDW_BSD_CRITICAL_TITLES[self.oem_ldw_bsd_side]
      ss.alertText2 = OEM_LDW_BSD_CRITICAL_REASON
      # Keep the existing stock HUD/CAN request even though this advisory won the screen.
      ss.alertHudVisual = self.AM.top_alert_without(self.sm.frame, OEM_LDW_BSD_CRITICAL_ALERT).visual_alert
    if self.oem_ldw_side and ss.alertType in (OEM_LDW_ALERT, MODEL_LDW_ALERT):
      ss.alertText1 = OEM_LDW_TITLES[self.oem_ldw_side]
    if self.model_ldw_overlap and ss.alertType == MODEL_LDW_ALERT:
      ss.alertSound = car.CarControl.HUDControl.AudibleAlert.none

  def update_alerts(self, CS):
    clear_event_types = set()
    if ET.WARNING not in self.state_machine.current_alert_types:
      clear_event_types.add(ET.WARNING)
    if self.enabled:
      clear_event_types.add(ET.NO_ENTRY)

    pers = LONGITUDINAL_PERSONALITY_MAP[self.personality]
    alerts = self.events.create_alerts(self.state_machine.current_alert_types, [self.CP, CS, self.sm, self.is_metric,
                                                                                self.state_machine.soft_disable_timer, pers])
    if not self.enabled and EventName.selfdriveInitializing in self.events.names:
      # Retain wrongGear in the state machine/logs, but explain the current
      # startup block when an early enable request also finds Park/Neutral.
      alerts = [a for a in alerts if a.alert_type != 'wrongGear/noEntry']
      self.AM.alerts.pop('wrongGear/noEntry', None)
    self.AM.add_many(self.sm.frame, alerts)
    self.AM.process_alerts(self.sm.frame, clear_event_types)

  def update_atc_events(self):
    if self.sm.alive['carrotMan']:
      atc_type = self.sm['carrotMan'].atcType
      if atc_type != self.atc_type_last:
        if "prepare" not in atc_type and "prepare" in self.atc_type_last: # fork left/right prepare -> fork left/right
          if "fork" in atc_type:
            self.events.add(EventName.audioLaneChange)
        elif "prepare" in atc_type:
          pass
        elif "turn" in atc_type and "turn" not in self.atc_type_last:   # fork left/right -> turn left/right
          self.events.add(EventName.audioTurn)
          direction = {"turn left": LaneChangeDirection.left, "turn right": LaneChangeDirection.right}.get(atc_type)
          if direction is not None:
            self.atc_turn_start = time.monotonic_ns()
            self.atc_turn_direction = direction
        self.atc_type_last = atc_type

  def publish_selfdriveState(self, CS):
    # selfdriveState
    ss_msg = messaging.new_message('selfdriveState')
    ss_msg.valid = True
    ss = ss_msg.selfdriveState
    ss.enabled = self.enabled
    ss.active = self.active
    ss.state = self.state_machine.state
    ss.engageable = not self.events.contains(ET.NO_ENTRY)
    if self.parked_dashcam is not None:
      self.parked_dashcam.publish_state(ss, self.parked_registration_deadline)
    ss.experimentalMode = self.experimental_mode
    ss.personality = self.personality

    ss.alertText1 = self.AM.current_alert.alert_text_1
    ss.alertText2 = self.AM.current_alert.alert_text_2
    ss.alertSize = self.AM.current_alert.alert_size
    ss.alertStatus = self.AM.current_alert.alert_status
    ss.alertType = self.AM.current_alert.alert_type
    ss.alertSound = self.AM.current_alert.audible_alert
    ss.alertHudVisual = self.AM.current_alert.visual_alert
    self.apply_oem_ldw_alert(ss)
    risk = getattr(self, 'pv5_steering_risk', None)
    if risk is not None:
      stamp = self.car_state_mono_time if REPLAY else ss_msg.logMonoTime
      ss.pv5SteeringLimitRisk = risk.update(self.sm, CS, self.car_state_valid, self.car_state_mono_time,
                                            stamp, stamp if REPLAY else boot_time_ns())
    if (self.AM.current_alert.alert_type in LANE_CHANGE_EVENTS and self.CP.carFingerprint == 'KIA_PV5' and not self.CP.notCar
        and pv5_parked_dashcam.fresh(self.car_state_valid, self.car_state_mono_time, ss_msg.logMonoTime)):
      apply_lane_change_popup(ss, CS, self.sm, ss_msg.logMonoTime)
    if self.lane_change_chime is not None:
      now = self.car_state_mono_time if REPLAY else ss_msg.logMonoTime
      inputs_valid = (self.sm.all_checks(['modelV2', 'carControl'])
                      and pv5_parked_dashcam.fresh(self.car_state_valid, self.car_state_mono_time, now)
                      and pv5_parked_dashcam.fresh(self.sm.valid['carControl'], self.sm.logMonoTime['carControl'], now))
      valid = self.active and inputs_valid
      quiet = can_play_lane_change_chime(ss) and ss.alertSound == car.CarControl.HUDControl.AudibleAlert.none
      ss.pv5LaneChangeChimeMonoTime = self.lane_change_chime.update(
        now, CS, self.sm['modelV2'], self.sm['carControl'], stamp=self.sm.logMonoTime['modelV2'], valid=valid, quiet=quiet,
        carried_pre_direction=carried_lane_change_wait_direction(ss), active_alert=ss.alertType == ACTIVE_EVENT,
        turn_side=intersection_direction(self.sm, now, CS.vEgo))
      if self.lane_change_complete is not None:
        stamp = self.sm.logMonoTime['modelV2']
        lateral_only = inputs_valid and completion_lateral_only(ss, CS, self.sm['carControl'])
        complete_valid = (self.initialized and ((valid and self.state_machine.state == State.enabled) or lateral_only)
                          and self.sm['deviceState'].started and self.sm['carControl'].latActive
                          and CS.canValid and not CS.canTimeout and CS.gearShifter == 'drive'
                          and not (CS.steeringPressed or CS.brakePressed or CS.regenBraking)
                          and pv5_parked_dashcam.fresh(self.sm.valid['modelV2'], stamp, now)
                          and self.car_state_mono_time > ss.pv5ParkedResumeMonoTime
                          and self.sm.logMonoTime['carControl'] > ss.pv5ParkedResumeMonoTime
                          and stamp > ss.pv5ParkedResumeMonoTime)
        self.lane_change_complete.update(ss, self.sm['modelV2'].meta, now, stamp,
                                         valid=complete_valid, lateral_only=lateral_only)

    ss.distanceTraveled = float(self.distance_traveled)
    ss.atcTurnStartMonoTime = self.atc_turn_start
    ss.atcTurnDirection = self.atc_turn_direction

    self.pm.send('selfdriveState', ss_msg)

    # onroadEvents - logged every second or on change
    if (self.sm.frame % int(1. / DT_CTRL) == 0) or (self.events.names != self.events_prev):
      ce_send = messaging.new_message('onroadEvents', len(self.events))
      ce_send.valid = True
      ce_send.onroadEvents = self.events.to_msg()
      self.pm.send('onroadEvents', ce_send)
    self.events_prev = self.events.names.copy()

  def update_parked_dashcam(self, CS):
    now = time.monotonic_ns()
    current_control = pv5_parked_dashcam.fresh(self.sm.valid['carControl'], self.sm.logMonoTime['carControl'], now)
    current_car = pv5_parked_dashcam.fresh(self.car_state_valid, self.car_state_mono_time, now)
    # Recording can start before the driving stack has produced a model result.
    allowed = (self.parked_dashcam_enabled and self.sm['deviceState'].started
               and not self.enabled and not self.active and self.state_machine.state == State.disabled
               and current_car and current_control
               and pv5_parked_dashcam.parked(CS, self.sm['carControl']))
    parked_gas = (self.parked_dashcam_enabled and current_car and CS.canValid and not CS.canTimeout
                  and str(CS.gearShifter) == 'park' and CS.gasPressed)
    standby = self.parked_telemetry_only_enabled
    stationary = standby and allowed and pv5_parked_dashcam.telemetry_stationary(CS)
    # MONOTONIC stops across suspend. Require continuous BOOTTIME observations
    # as well while the opt-in standby interval is being measured.
    boot_ns = time.clock_gettime_ns(time.CLOCK_BOOTTIME) if stationary and hasattr(time, 'CLOCK_BOOTTIME') else None
    requested = self.parked_dashcam.update(allowed, now, parked_gas=parked_gas, standby=standby, stationary=stationary, boot_ns=boot_ns)
    if (not requested and 0 < self.parked_dashcam.last_resume < self.sm.logMonoTime['controlsState'] and
        pv5_parked_dashcam.fresh(self.sm.valid['controlsState'], self.sm.logMonoTime['controlsState'], now) and
        self.sm['controlsState'].pv5SteeringZeroWaiting):
      self.events.add(EventName.pv5SteeringZeroChecking)
    if (requested and self.sm['parkedDashcamState'].inferencePaused
        and pv5_parked_dashcam.fresh(self.sm.valid['parkedDashcamState'], self.sm.logMonoTime['parkedDashcamState'], now)):
      self.events.add(EventName.dashcamMode)
    if self.parked_dashcam.resume_after and not requested:
      pose = self.sm['livePose']
      after = self.parked_dashcam.resume_after
      downstream_services = ('longitudinalPlan', 'livePose', 'radarState', 'liveCalibration', 'liveParameters', 'driverAssistance')
      new_plan_and_pose = all(after < self.sm.logMonoTime[k] <= now and now - self.sm.logMonoTime[k] < pv5_parked_dashcam.FRESH_NS
                             for k in ('longitudinalPlan', 'livePose'))
      downstream = (self.sm.all_checks(downstream_services) and new_plan_and_pose
                    and pose.inputsOK and pose.sensorsOK and pose.posenetOK
                    and pv5_parked_dashcam.pose_measurement_ready(self.sm, now, after)
                    and pv5_parked_dashcam.monitoring_ready(self.sm, now, after))
    else:
      downstream = False
    if self.parked_dashcam.block_engagement(
        pv5_parked_dashcam.fresh(self.sm.valid['modelV2'], self.sm.logMonoTime['modelV2'], now),
        self.sm['modelV2'].timestampEof, self.sm['longitudinalPlan'].modelMonoTime, downstream):
      if EventName.selfdriveInitializing not in self.events.names:
        self.events.add(EventName.selfdriveInitializing)

  def step(self):
    CS = self.data_sample()
    self.update_impact_dashcam(CS)
    self.update_events(CS)
    if self.parked_dashcam is not None:
      self.update_parked_dashcam(CS)
    if self.impact_dashcam.pending:
      self.events.add(EventName.impactDetected)
    if self.impact_dashcam.committed:
      self.events.add(EventName.impactDashcamReboot)
    if not self.CP.passive and self.initialized:
      self._update_pv5_brake_engagement(CS)
      self.enabled, self.active = self.state_machine.update(self.events)
    self.update_alerts(CS)

    self.update_system_ready_alert(CS)
    self.update_nnff_alert(CS)

    self.publish_selfdriveState(CS)

    self.CS_prev = CS

  def read_personality_param(self):
    try:
      return int(self.params.get('LongitudinalPersonality'))
    except (ValueError, TypeError):
      return log.LongitudinalPersonality.standard

  def params_thread(self, evt):
    while not evt.is_set():
      self.is_metric = self.params.get_bool("IsMetric")
      self.experimental_mode = self.params.get_bool("ExperimentalMode") and self.CP.openpilotLongitudinalControl
      self.personality = self.read_personality_param()
      if self.parked_dashcam is not None:
        self.parked_dashcam_enabled = pv5_parked_dashcam.setting_enabled(self.params)
        self.parked_telemetry_only_enabled = self.params.get_bool(pv5_parked_dashcam.TELEMETRY_ONLY_PARAM)
        # Keep marker I/O in this existing settings thread, and only inspect it
        # for a real configured PV5 after the existing Park confirmation.
        if self.parked_dashcam_enabled and self.parked_dashcam.requested and hasattr(time, 'CLOCK_BOOTTIME'):
          now_boot = time.clock_gettime_ns(time.CLOCK_BOOTTIME)
          self.parked_registration_deadline = registration_deadline(now_boot) or 0
        else:
          self.parked_registration_deadline = 0
      time.sleep(0.1)

  def run(self):
    e = threading.Event()
    t = threading.Thread(target=self.params_thread, args=(e, ))
    try:
      t.start()
      while True:
        self.step()
        self.rk.monitor_time()
    finally:
      e.set()
      t.join()


def main():
  # Pair short 100Hz state/control work on core6, leaving core4 for planning
  # and radar preprocessing. Camerad remains SCHED_OTHER on the same core.
  config_realtime_process(6, Priority.CTRL_HIGH)
  s = SelfdriveD()
  s.run()

if __name__ == "__main__":
  main()
