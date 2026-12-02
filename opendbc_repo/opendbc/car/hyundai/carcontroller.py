from collections import deque
from math import degrees, isfinite

import numpy as np
from opendbc.car.hyundai.scalar import clip_float
from opendbc.can import CANPacker
from opendbc.car import Bus, DT_CTRL, apply_driver_steer_torque_limits, common_fault_avoidance, make_tester_present_msg, structs, apply_std_steer_angle_limits
from opendbc.car.common.conversions import Conversions as CV
from opendbc.car.hyundai import hyundaicanfd, hyundaican
from opendbc.car.hyundai.carstate import CarState
from opendbc.car.hyundai.pv5_ccnc_display import Pv5CcncDisplay, supported as pv5_ccnc_supported
from opendbc.car.hyundai.pv5_steering_handoff import Pv5SteeringHandoff
from opendbc.car.hyundai.pv5_yaw_source import Pv5YawSource
from opendbc.car.hyundai.pv5_yaw_tracking import Pv5YawTracking
from opendbc.car.hyundai.stopping import CanfdStopping
from opendbc.car.hyundai.steering_handover import SteeringHandover
from opendbc.car.hyundai.steering_recovery import SimpleSteeringRecovery, DEFAULT_RELEASE_MS, DEFAULT_RECOVERY_MS, read_recovery_settings
from opendbc.car.hyundai.scc_decel import (
  CameraSccSource, StockDecelAssist, Decision, eligible as scc_decel_eligible,
  packet_allowed as scc_packet_allowed, GasOverrideAdmission, DECEL_JERK, RELEASE_JERK,
)
from opendbc.car.carlog import carlog
from openpilot.common.pv5_scc_warning import WarningInputs, capture_inputs, write_inputs
from opendbc.car.hyundai.hyundaicanfd import CanBus
from opendbc.car.hyundai.values import HyundaiFlags, Buttons, CarControllerParams, CAR, CAN_GEARS, HyundaiExtFlags
from opendbc.car.interfaces import CarControllerBase
from opendbc.car.vehicle_model import VehicleModel
from opendbc.car.hyundai.values import get_pedal_interceptor_params
from opendbc.car.pedal_interceptor import PedalInterceptor
from openpilot.common.filter_simple import MyMovingAverage

VisualAlert = structs.CarControl.HUDControl.VisualAlert
LongCtrlState = structs.CarControl.Actuators.LongControlState
GearShifter = structs.CarState.GearShifter


from openpilot.common.params import Params
from openpilot.common.pv5_steer_recovery_params import ADAPTIVE, SIMPLE, STOCK, read_recovery_mode

# EPS faults if you apply torque while the steering angle is above 90 degrees for more than 1 second
# All slightly below EPS thresholds to avoid fault
MAX_ANGLE = 85
MAX_ANGLE_FRAMES = 89
MAX_ANGLE_CONSECUTIVE_FRAMES = 2
DRIVER_TORQUE_FILTER_TAU = 0.12
PRE_OVERRIDE_PREDICTION_TIME = 0.15
PRE_OVERRIDE_START_RATIO = 0.90
PRE_OVERRIDE_FULL_RATIO = 1.05
PRE_OVERRIDE_RAW_MIN_RATIO = 0.70
PRE_OVERRIDE_FILTERED_MIN_RATIO = 0.65
PRE_OVERRIDE_MIN_RATE_RATIO = 0.50
PRE_OVERRIDE_CONFIRM_FRAMES = 2
PRE_OVERRIDE_MAX_TORQUE_DELTA = -10.0
LOW_SPEED_ANGLE_RATE_RAMP_SPEED = 15.0 * CV.KPH_TO_MS
MID_SPEED_ANGLE_RATE_LIMIT_SPEED = 40.0 * CV.KPH_TO_MS
LARGE_ANGLE_UNWIND_RATE = 1.5  # deg/tick: allow a quicker return from the EPS fault-angle region
CANFD_JERK_UPPER_MIN = 1.0
CANFD_JERK_LIMIT_MAX = 5.0
CANFD_JERK_ERROR_DELAY = 0.5
CANFD_JERK_ERROR_FILTER_TIME = 0.4
CANFD_JERK_ERROR_DEADBAND = 0.25
CANFD_JERK_ERROR_FULL_SCALE = 0.5
CANFD_JERK_RELEASE_THRESHOLD = 0.1
# Some CAN-FD SCC implementations need a higher lower-jerk limit to follow sustained
# deceleration requests. Keep the historical MPC-jerk limit as the default and blend
# toward this stock-like feedforward only after measured under-deceleration.
CANFD_JERK_LOWER_ACCEL_BP = [0.0, 0.8, 1.2, 1.5, 2.0, 2.5, 3.2]
CANFD_JERK_LOWER_LIMIT_V = [1.2, 1.2, 1.2, 1.7, 3.0, 3.3, 3.7]

vibrate_intervals = [
  (0.0, 0.5),
  (1.0, 1.5),
  #(2.5, 3.0),
  #(3.5, 4.0),
  (5.0, 5.5),
  (6.0, 6.5),
  (7.5, 8.0),
]

def process_hud_alert(enabled, fingerprint, hud_control):
  sys_warning = (hud_control.visualAlert in (VisualAlert.steerRequired, VisualAlert.ldw))

  # initialize to no line visible
  # TODO: this is not accurate for all cars
  sys_state = 1
  if hud_control.leftLaneVisible and hud_control.rightLaneVisible or sys_warning:  # HUD alert only display when LKAS status is active
    sys_state = 3 if enabled or sys_warning else 4
  elif hud_control.leftLaneVisible:
    sys_state = 5
  elif hud_control.rightLaneVisible:
    sys_state = 6

  # initialize to no warnings
  left_lane_warning = 0
  right_lane_warning = 0
  if hud_control.leftLaneDepart:
    left_lane_warning = 1 if fingerprint in (CAR.GENESIS_G90, CAR.GENESIS_G80) else 2
  if hud_control.rightLaneDepart:
    right_lane_warning = 1 if fingerprint in (CAR.GENESIS_G90, CAR.GENESIS_G80) else 2

  return sys_warning, sys_state, left_lane_warning, right_lane_warning

def rate_limit(x, x_last, lo, hi):
  return clip_float(x, x_last + lo, x_last + hi)


def calculate_canfd_jerk_limits(accel: float, jerk: float, tracking_error: float = 0.0) -> tuple[float, float]:
  jerk_u = np.clip(jerk * 2.0, CANFD_JERK_UPPER_MIN, CANFD_JERK_LIMIT_MAX)
  jerk_l_mpc = np.clip(-jerk * 4.0, 1.0, CANFD_JERK_LIMIT_MAX)

  # A clearly positive jerk means the plan is releasing deceleration. In that case, or when
  # the vehicle is already tracking the request, return to the historical jerk-based
  # limit immediately instead of allowing acceleration demand alone to hold braking.
  assist_ratio = 0.0
  if jerk <= CANFD_JERK_RELEASE_THRESHOLD:
    assist_ratio = np.clip((tracking_error - CANFD_JERK_ERROR_DEADBAND) / CANFD_JERK_ERROR_FULL_SCALE, 0.0, 1.0)

  decel_request = max(0.0, -accel)
  jerk_l_feedforward = np.interp(decel_request, CANFD_JERK_LOWER_ACCEL_BP, CANFD_JERK_LOWER_LIMIT_V)
  jerk_l_assist = 1.0 + assist_ratio * (jerk_l_feedforward - 1.0)
  jerk_l = np.clip(max(jerk_l_mpc, jerk_l_assist), 1.0, CANFD_JERK_LIMIT_MAX)
  return float(jerk_u), float(jerk_l)

def angle_comfort_rate_limit(target_sw, last_sw_deg, v_ego, model_v2):
  """One steering-wheel rate budget from the unchanged independent bounds."""
  y_std_1s = 0.1
  if model_v2 is not None and len(model_v2.position.yStd) > 10:
    value = float(model_v2.position.yStd[10])
    if np.isfinite(value) and value >= 0.0:
      y_std_1s = value
  model_rate = float(np.interp(y_std_1s, [0.1, 0.2, 0.4], [2.0, 1.5, 0.8]))
  speed_rate = (float(np.interp(v_ego,
                              [0.0, LOW_SPEED_ANGLE_RATE_RAMP_SPEED, MID_SPEED_ANGLE_RATE_LIMIT_SPEED],
                              [0.8, 1.1, 0.8]))
                if v_ego < MID_SPEED_ANGLE_RATE_LIMIT_SPEED else model_rate)
  error_rate = 1.0 if abs(target_sw - last_sw_deg) > 20.0 else model_rate
  budget = min(model_rate, speed_rate, error_rate)
  if abs(last_sw_deg) >= MAX_ANGLE and last_sw_deg * (target_sw - last_sw_deg) < 0.0:
    budget = max(budget, LARGE_ANGLE_UNWIND_RATE)
  return budget


def apply_steer_angle_limits_physics(desired_sw_deg: float,
                                     last_sw_deg: float,
                                     v_ego: float,
                                     steering_sw_deg: float,
                                     lat_active: bool,
                                     wheelbase_m: float,
                                     steer_ratio: float,
                                     steer_sw_max_deg: float,
                                     model_v2=None) -> float:
  max_lat_accel = 8.5   # m/s^2
  max_lat_jerk  = 4.0   # m/s^3
  v = max(float(v_ego), 1.0)

  target_sw = clip_float(desired_sw_deg, -steer_sw_max_deg, steer_sw_max_deg)
  max_sw_rate_deg_per_tick = angle_comfort_rate_limit(target_sw, last_sw_deg, v_ego, model_v2)

  target_rw = target_sw / steer_ratio
  last_rw   = float(last_sw_deg) / steer_ratio

  # --- accel limit ---
  rw_max_rad = np.arctan((max_lat_accel * wheelbase_m) / (v * v))
  rw_max = float(np.degrees(rw_max_rad))

  # --- jerk -> rate limit ---
  sec2 = 1.2
  max_drw_dt = (max_lat_jerk * wheelbase_m) / (v * v * sec2)     # rad/s
  max_drw_per_tick = max_drw_dt * DT_CTRL                        # rad/tick
  max_drw_per_tick_deg = float(np.degrees(max_drw_per_tick))

  max_drw_per_tick_deg = min(
    max_drw_per_tick_deg,
    max_sw_rate_deg_per_tick / steer_ratio
  )

  # --- rate limit ---
  cmd_rw = rate_limit(target_rw, last_rw, -max_drw_per_tick_deg, max_drw_per_tick_deg)

  # --- accel clip ---
  cmd_rw = clip_float(cmd_rw, -rw_max, rw_max)

  if not lat_active:
    cmd_rw = float(steering_sw_deg) / steer_ratio

  cmd_sw = cmd_rw * steer_ratio
  return clip_float(cmd_sw, -steer_sw_max_deg, steer_sw_max_deg)

class CarController(CarControllerBase):
  def __init__(self, dbc_names, CP):
    super().__init__(dbc_names, CP)
    self.CAN = CanBus(CP)
    self.params = CarControllerParams(CP)
    self.packer = CANPacker(dbc_names[Bus.pt])
    self.angle_limit_counter = 0

    self.accel_last = 0
    self.accel_value_last = 0.0
    self.display_lead_lateral = hyundaicanfd.DisplayLeadLateralFilter()
    self.pv5_ccnc_display = Pv5CcncDisplay() if pv5_ccnc_supported(CP) else None
    self.canfd_stopping = (CanfdStopping()
                           if CP.flags & HyundaiFlags.CANFD and CP.openpilotLongitudinalControl else None)
    self.apply_torque_last = 0
    self.car_fingerprint = CP.carFingerprint
    pedal_interceptor_params = get_pedal_interceptor_params(CP)
    self.pedal_interceptor = (PedalInterceptor(CANPacker(dbc_names[Bus.party]), pedal_interceptor_params)
                              if pedal_interceptor_params is not None else None)
    self.last_button_frame = 0

    self.hyundai_jerk = HyundaiJerk()
    # Startup-only opt-in: changing this experiment requires an offroad restart.
    self.scc_decel_enabled = scc_decel_eligible(CP) and Params().get_bool("Pv5SccDecelAssist")
    self.scc_override_admission = GasOverrideAdmission() if self.scc_decel_enabled else None
    self.scc_decel_source = CameraSccSource(hyundaicanfd.hkg_can_fd_checksum) if self.scc_decel_enabled else None
    self.scc_decel = StockDecelAssist() if self.scc_decel_enabled else None
    self.scc_decel_decision = Decision(0.0)
    self.scc_decel_applied = Decision(0.0)
    self.scc_warning_applied = WarningInputs()
    self.speedCameraHapticEndFrame = 0
    self.hapticFeedbackWhenSpeedCamera = 0
    self.max_angle_frames = MAX_ANGLE_FRAMES
    self.blinking_signal = False # 1Hz
    self.blinking_frame = int(1.0 / DT_CTRL)
    self.soft_hold_mode = 2

    self.activateCruise = 0
    self.button_wait = 12
    self.cruise_buttons_msg_values = None
    self.cruise_buttons_msg_cnt = 0
    self.button_spamming_count = 0
    self.prev_clu_speed = 0
    self.button_spam1 = 8
    self.button_spam2 = 30
    self.button_spam3 = 1

    self.apply_angle_last = 0
    self.steering_template_ready = False
    self.lkas_max_torque = 0
    self.angle_max_torque = 250
    self.steering_pressed_prev = False
    self.steering_pressed_frames = 0
    self.recovering_from_override = False
    self.full_recovery_frames = 0
    self.repeated_override_count = 0
    self.override_latched = False
    self.override_release_frames = 0
    self.driver_torque_filtered = 0.0
    self.driver_torque_filtered_prev = 0.0
    self.pre_override_frames = 0

    self.steer_handover = SteeringHandover()
    self.handover_model_frame = None
    self.handover_model_time = 0
    self.simple_steer_recovery = SimpleSteeringRecovery()
    self.pv5_steer_recovery_mode = STOCK
    self.simple_steer_release_ms = DEFAULT_RELEASE_MS
    self.simple_steer_recovery_ms = DEFAULT_RECOVERY_MS
    self.previous_steering_authority = 0.0
    self.pv5_steering_handoff = Pv5SteeringHandoff()
    self.pv5_steer_direction_guide = False
    self.pv5_yaw_source = None
    self.pv5_yaw_tracking = None

    self.lkas11_active = False

    self.canfd_debug = 0
    self.MainMode_ACC_trigger = 0
    self.LFA_trigger = 0

    self.activeCarrot = 0
    self.camera_scc_params = Params().get_int("HyundaiCameraSCC")
    self.is_ldws_car = Params().get_bool("IsLdwsCar")
    self.enable_corner_radar = 0
    self.paddle_mode = Params().get_int("PaddleMode")

    self.steerDeltaUpOrg = self.steerDeltaUp = self.steerDeltaUpLC = self.params.STEER_DELTA_UP
    self.steerDeltaDownOrg = self.steerDeltaDown = self.steerDeltaDownLC = self.params.STEER_DELTA_DOWN

  def _apply_scc_decel(self, CC, CS, now_nanos, accel):
    if not self.scc_decel_enabled:
      return accel, True
    allowed = scc_packet_allowed(CC, CS, now_nanos, self.CAN.ECAN)
    observation = self.scc_decel_source.update(getattr(CS, "cp_cam", None), self.CAN.CAM, now_nanos)
    extra_allowed = (allowed and CC.longActive and CC.actuators.longControlState == LongCtrlState.pid
                     and CS.softHoldActive == 0 and CS.out.carrotCruise == 0 and CS.scc_control is not None)
    self.scc_decel_decision = self.scc_decel.update(accel, observation, now_nanos, extra_allowed)
    return self.scc_decel_decision.accel if allowed else 0.0, allowed

  def update(self, CC, CS, now_nanos):
    scc_gas_allowed = (self.scc_override_admission.update(CC, CS, now_nanos, self.CAN.ECAN)
                       if self.scc_override_admission is not None else False)

    if not self.steering_template_ready and self.CP.flags & HyundaiFlags.CANFD and self.CP.flags & HyundaiFlags.CAMERA_SCC:
      template = CS.lfa_alt if self.CP.flags & HyundaiFlags.ANGLE_CONTROL else CS.lfa
      self.steering_template_ready = template is not None
      if not self.steering_template_ready and CC.latActive:
        # Do not run an invisible steering ramp while camera TX discovery is
        # pending. Inactive handling below tracks the wheel and clears torque
        # and handover history, so the first emitted command starts bounded.
        CC = CC.as_builder()
        CC.latActive = False
        CC = CC.as_reader()

    pv5_handoff = self.pv5_steering_handoff
    if self.frame % 50 == 0:
      params = Params()
      if self.pv5_ccnc_display is not None:
        self.pv5_ccnc_display.configure(params)
      pv5_handoff_supported = (self.CP.brand == "hyundai" and self.CP.carFingerprint == CAR.KIA_PV5
                               and self.CP.flags & HyundaiFlags.ANGLE_CONTROL and not self.CP.notCar)
      self.pv5_steer_recovery_mode = read_recovery_mode(params) if pv5_handoff_supported else STOCK
      if self.pv5_steer_recovery_mode == SIMPLE:
        self.simple_steer_release_ms, self.simple_steer_recovery_ms = read_recovery_settings(params)
      elif self.pv5_steer_recovery_mode == ADAPTIVE:
        if self.simple_steer_recovery.enabled or self.simple_steer_recovery.returning:
          # Continue from the actual previous authority when switching modes.
          # The simple recovery state must not keep selecting a cap in adaptive mode.
          pv5_handoff.authority_limit = self.previous_steering_authority
          self.simple_steer_recovery.reset()
      self.pv5_steer_direction_guide = bool(pv5_handoff_supported and params.get_bool("Pv5SteerDirectionGuide"))
      yaw_enabled = (pv5_handoff_supported and not self.CP.passive and self.CAN.ECAN == 0
                     and self.CP.flags & HyundaiFlags.CANFD and params.get_bool("Pv5YawTrackingAssist"))
      if bool(yaw_enabled) != (self.pv5_yaw_source is not None):
        self.pv5_yaw_source = Pv5YawSource() if yaw_enabled else None
        self.pv5_yaw_tracking = Pv5YawTracking() if yaw_enabled else None
      self.max_angle_frames = params.get_int("MaxAngleFrames")
      steerMax = params.get_int("CustomSteerMax")
      steerDeltaUp = params.get_int("CustomSteerDeltaUp")
      steerDeltaDown = params.get_int("CustomSteerDeltaDown")
      steerDeltaUpLC = params.get_int("CustomSteerDeltaUpLC")
      steerDeltaDownLC = params.get_int("CustomSteerDeltaDownLC")
      if steerMax > 0:
        self.params.STEER_MAX = steerMax
      if steerDeltaUp > 0:
        self.steerDeltaUp = steerDeltaUp
        #self.params.ANGLE_TORQUE_UP_RATE = steerDeltaUp
      else:
        self.steerDeltaUp = self.steerDeltaUpOrg
      if steerDeltaDown > 0:
        self.steerDeltaDown = steerDeltaDown
        #self.params.ANGLE_TORQUE_DOWN_RATE = steerDeltaDown
      else:
        self.steerDeltaDown = self.steerDeltaDownOrg

      if steerDeltaUpLC > 0:
        self.steerDeltaUpLC = steerDeltaUpLC
      else:
        self.steerDeltaUpLC = self.steerDeltaUp
      if steerDeltaDownLC > 0:
        self.steerDeltaDownLC = steerDeltaDownLC
      else:
        self.steerDeltaDownLC = self.steerDeltaDown

      self.soft_hold_mode = 1 if params.get_int("AutoCruiseControl") > 1 else 2
      self.hapticFeedbackWhenSpeedCamera = int(params.get_int("HapticFeedbackWhenSpeedCamera"))

      self.button_spam1 = params.get_int("CruiseButtonTest1")
      self.button_spam2 = params.get_int("CruiseButtonTest2")
      self.button_spam3 = params.get_int("CruiseButtonTest3")
      self.speed_from_pcm = params.get_int("SpeedFromPCM")

      self.canfd_debug = params.get_int("CanfdDebug")
      self.camera_scc_params = params.get_int("HyundaiCameraSCC")
      self.enable_corner_radar = params.get_int("EnableCornerRadar")
      self.paddle_mode = params.get_int("PaddleMode")

    actuators = CC.actuators
    hud_control = CC.hudControl

    if hud_control.modelDesire in [3,4]:
      self.params.STEER_DELTA_UP = self.steerDeltaUpLC
      self.params.STEER_DELTA_DOWN = self.steerDeltaDownLC
    else:
      self.params.STEER_DELTA_UP = self.steerDeltaUp
      self.params.STEER_DELTA_DOWN = self.steerDeltaDown

    angle_control = self.CP.flags & HyundaiFlags.ANGLE_CONTROL
    camera_scc = self.CP.flags & HyundaiFlags.CAMERA_SCC
    adaptive_recovery = self.pv5_steer_recovery_mode == ADAPTIVE
    simple_recovery = self.pv5_steer_recovery_mode == SIMPLE
    use_pv5_handoff = angle_control and (adaptive_recovery or self.pv5_steer_direction_guide or pv5_handoff.engaged)
    wheel_angle = CS.out.steeringAngleDeg
    requested_angle = actuators.steeringAngleDeg
    speed = CS.out.vEgoRaw
    wheelbase = self.CP.wheelbase
    steer_ratio = self.CP.steerRatio
    previous_angle = self.apply_angle_last
    driver_torque = float(CS.out.steeringTorque)
    actuator_torque = actuators.torque
    handoff_lat_active = CC.latActive
    invalid_handoff_inputs = use_pv5_handoff and (
      not all(isfinite(value) for value in (wheel_angle, requested_angle, previous_angle, speed, wheelbase,
                                            steer_ratio, driver_torque, actuator_torque))
      or wheelbase <= 0 or steer_ratio <= 0
    )
    if invalid_handoff_inputs:
      # Malformed steering inputs must not reach an active CAN command.
      if CC.latActive:
        CC = CC.as_builder()
        CC.latActive = False
        CC = CC.as_reader()
      wheel_angle = wheel_angle if isfinite(wheel_angle) else 0.0
      requested_angle = previous_angle = wheel_angle
      speed = 0.0
      wheelbase = steer_ratio = 1.0
      actuator_torque = driver_torque = 0.0

    # steering torque
    new_torque = int(round(actuator_torque * self.params.STEER_MAX))
    apply_torque = apply_driver_steer_torque_limits(new_torque, self.apply_torque_last, driver_torque, self.params)

    # >90 degree steering fault prevention
    self.angle_limit_counter, apply_steer_req = common_fault_avoidance(abs(wheel_angle) >= MAX_ANGLE, CC.latActive,
                                                                       self.angle_limit_counter, self.max_angle_frames,
                                                                       MAX_ANGLE_CONSECUTIVE_FRAMES)

    #apply_angle = apply_std_steer_angle_limits(actuators.steeringAngleDeg, self.apply_angle_last, CS.out.vEgoRaw,
    #                                           CS.out.steeringAngleDeg, CC.latActive, self.params.ANGLE_LIMITS)

    apply_angle = apply_steer_angle_limits_physics(
      requested_angle,
      previous_angle,
      speed,
      wheel_angle,
      CC.latActive,
      wheelbase,
      steer_ratio,
      self.params.ANGLE_LIMITS.STEER_ANGLE_MAX,
      CS.modelV2,
    )


    if angle_control:
      apply_steer_req = CC.latActive

    angle_torque_cap = self.angle_max_torque

    steering_pressed_rising = CS.out.steeringPressed and not self.steering_pressed_prev
    pv5_override_filter = self.CP.brand == "hyundai" and self.CP.carFingerprint == CAR.KIA_PV5 and angle_control
    self.steering_pressed_frames = (
      self.steering_pressed_frames + 1 if pv5_override_filter and CS.out.steeringPressed and CC.latActive else 0
    )
    if steering_pressed_rising:
      # Yield immediately; only the repeated-override recovery penalty needs a sustained press.
      self.recovering_from_override = True
    counted_override = (
      self.steering_pressed_frames == int(0.3 / DT_CTRL) if pv5_override_filter else steering_pressed_rising
    )
    if counted_override:
      if 0 < self.full_recovery_frames < int(5.0 / DT_CTRL):
        self.repeated_override_count = min(self.repeated_override_count + 1, 3)
      self.full_recovery_frames = 0

    torque_threshold = max(self.params.STEER_THRESHOLD, 1.0)
    # Filter signed torque so alternating sensor noise cancels out before its
    # magnitude is used for pre-override prediction.
    driver_torque_abs = abs(driver_torque)
    if not CC.latActive:
      self.driver_torque_filtered = driver_torque
      self.driver_torque_filtered_prev = driver_torque
      self.pre_override_frames = 0
    else:
      torque_filter_alpha = DT_CTRL / (DRIVER_TORQUE_FILTER_TAU + DT_CTRL)
      self.driver_torque_filtered_prev = self.driver_torque_filtered
      self.driver_torque_filtered += torque_filter_alpha * (driver_torque - self.driver_torque_filtered)

    driver_torque_filtered_abs = abs(self.driver_torque_filtered)
    driver_torque_filtered_prev_abs = abs(self.driver_torque_filtered_prev)
    driver_torque_rate = max(0.0, (driver_torque_filtered_abs - driver_torque_filtered_prev_abs) / DT_CTRL)
    torque_ratio = driver_torque_filtered_abs / torque_threshold
    raw_torque_ratio = driver_torque_abs / torque_threshold
    predicted_torque_ratio = (
      driver_torque_filtered_abs + driver_torque_rate * PRE_OVERRIDE_PREDICTION_TIME
    ) / torque_threshold
    pre_override_candidate = (
      CC.latActive and
      not CS.out.steeringPressed and
      raw_torque_ratio > PRE_OVERRIDE_RAW_MIN_RATIO and
      torque_ratio > PRE_OVERRIDE_FILTERED_MIN_RATIO and
      predicted_torque_ratio > PRE_OVERRIDE_START_RATIO and
      driver_torque_rate > torque_threshold * PRE_OVERRIDE_MIN_RATE_RATIO
    )
    self.pre_override_frames = self.pre_override_frames + 1 if pre_override_candidate else 0
    pre_override_yield = 0.0
    if self.pre_override_frames >= PRE_OVERRIDE_CONFIRM_FRAMES:
      pre_override_yield = float(np.interp(
        predicted_torque_ratio,
        [PRE_OVERRIDE_START_RATIO, PRE_OVERRIDE_FULL_RATIO],
        [0.0, 1.0],
      ))
    recovery_allowed = False

    if CS.out.steeringPressed:
      # Start yielding immediately when driver override is confirmed.
      self.override_latched = True
      self.override_release_frames = 0
      torque_delta = -20.0
    elif pre_override_yield > 0.0:
      # Start handing off gently before steeringPressed flips to avoid a sharp torque drop.
      torque_delta = PRE_OVERRIDE_MAX_TORQUE_DELTA * pre_override_yield
    elif self.lkas_max_torque >= self.angle_max_torque:
      # Once fully recovered, hold full authority until the next driver override.
      torque_delta = 0.0
    elif self.override_latched:
      # Hold reduced authority until driver torque stays below 60% for 0.2 seconds.
      self.override_release_frames = self.override_release_frames + 1 if torque_ratio < 0.6 else 0
      if self.override_release_frames >= int(0.2 / DT_CTRL):
        self.override_latched = False
        self.override_release_frames = 0
        recovery_allowed = True
      else:
        torque_delta = 0.0
    else:
      recovery_allowed = True

    if recovery_allowed:
      # Use one-second model uncertainty to set the base torque recovery time.
      # Missing or invalid model data falls back to a moderate 1.5-second recovery.
      y_std_1s = 0.2
      if CS.modelV2 is not None and len(CS.modelV2.position.yStd) > 10:
        model_y_std_1s = float(CS.modelV2.position.yStd[10])
        if np.isfinite(model_y_std_1s) and model_y_std_1s >= 0.0:
          y_std_1s = model_y_std_1s

      recovery_time = float(np.interp(y_std_1s, [0.1, 0.2, 0.3, 0.4], [0.5, 0.8, 1.5, 3.0]))
      recovery_time = max(recovery_time, float(np.interp(
        self.repeated_override_count,
        [0, 1, 2, 3],
        [0.1, 1.0, 2.0, 3.0],
      )))
      base_rate_up = (self.angle_max_torque - self.params.ANGLE_MIN_TORQUE) * DT_CTRL / recovery_time

      # During recovery, taper the rate to zero. Only steeringPressed can reduce authority.
      torque_delta = base_rate_up * float(np.interp(torque_ratio, [0.6, 0.8], [1.0, 0.0]))
    self.lkas_max_torque = clip_float(self.lkas_max_torque + torque_delta, self.params.ANGLE_MIN_TORQUE, angle_torque_cap)

    if not CS.out.steeringPressed and self.recovering_from_override and self.lkas_max_torque >= self.angle_max_torque:
      self.recovering_from_override = False
      self.full_recovery_frames = 1
    elif not CS.out.steeringPressed and self.full_recovery_frames > 0:
      self.full_recovery_frames += 1
      if self.full_recovery_frames >= int(5.0 / DT_CTRL):
        self.full_recovery_frames = 0
        self.repeated_override_count = 0

    if not CC.latActive:
      apply_torque = 0
      self.lkas_max_torque = 0
      self.recovering_from_override = False
      self.full_recovery_frames = 0
      self.repeated_override_count = 0
      self.override_latched = False
      self.override_release_frames = 0
      self.driver_torque_filtered = 0.0
      self.driver_torque_filtered_prev = 0.0
      self.pre_override_frames = 0

    self.steering_pressed_prev = CS.out.steeringPressed if CC.latActive else False

    # Keep legacy history independent, but let an active handover select total
    # authority. A legacy max() would bypass its error-dependent recovery rate.
    steering_authority = self.lkas_max_torque
    if angle_control:
      model = CS.modelV2
      if model is not None and model.frameId != self.handover_model_frame:
        self.handover_model_frame = model.frameId
        self.handover_model_time = now_nanos
      model_valid = (model is not None and 0 <= now_nanos - self.handover_model_time <= 150_000_000 and
                     len(model.position.yStd) > 10 and np.isfinite(model.position.yStd[10]) and
                     0 <= model.position.yStd[10] <= 0.3)
      previous_handover_state = self.steer_handover.state
      target_error = requested_angle - wheel_angle
      command_error = apply_angle - wheel_angle
      steering_authority = self.steer_handover.update(
        # Combined convergence/release recovery is standard for angle control.
        mode=3, now=now_nanos * 1e-9, baseline=self.lkas_max_torque,
        minimum=self.params.ANGLE_MIN_TORQUE, maximum=self.angle_max_torque,
        driver=driver_torque, threshold=torque_threshold, pressed=CS.out.steeringPressed,
        target_error=target_error, command_error=command_error, speed=CS.out.vEgoRaw,
        wheelbase=self.CP.wheelbase, steer_ratio=self.CP.steerRatio, active=CC.latActive,
        valid=bool(CS.out.canValid and not CS.out.steerFaultTemporary and not CS.out.steerFaultPermanent and model_valid),
      )
      if self.CP.carFingerprint == CAR.KIA_PV5 and not adaptive_recovery:
        steering_authority = self.simple_steer_recovery.update(
          enabled=simple_recovery, now=now_nanos * 1e-9,
          legacy=steering_authority, previous=self.previous_steering_authority,
          minimum=self.params.ANGLE_MIN_TORQUE, maximum=self.angle_max_torque,
          active=CC.latActive, valid=bool(CS.out.canValid and not CS.out.canTimeout
                                        and not CS.out.steerFaultTemporary and not CS.out.steerFaultPermanent
                                        and model_valid),
          pressed=CS.out.steeringPressed, driver_ratio=torque_ratio,
          pre_override_yield=pre_override_yield,
          release_ms=self.simple_steer_release_ms, recovery_ms=self.simple_steer_recovery_ms,
          target_error=target_error, command_error=command_error, speed=CS.out.vEgoRaw,
          wheelbase=self.CP.wheelbase, steer_ratio=self.CP.steerRatio,
        )
      if self.frame % 100 == 0 or previous_handover_state != self.steer_handover.state:
        carlog.info("SteeringHandover mode=3 state=%s effort=%.3f error=%.3f legacy=%.1f cap=%.1f simple=%s",
                    self.steer_handover.state, self.steer_handover.effort or 0.0,
                    self.steer_handover.error, self.lkas_max_torque, steering_authority,
                    simple_recovery)
    stock_emergency = use_pv5_handoff and camera_scc and hyundaicanfd.stock_emergency_steering(CS)
    if stock_emergency:
      # The OEM sender owns the frames. A fresh, active template provides the
      # last commanded angle for handback. Otherwise start from the wheel.
      parser = getattr(CS, "cp_cam", None)
      fresh_alt = CS.lfa_alt is not None and pv5_handoff.can_fresh(parser, now_nanos, 0xCB, "LFA_ALT", "LKAS_ANGLE_CMD")
      apply_angle = wheel_angle
      steering_authority = 0.0
      if fresh_alt and CS.lfa_alt["LKAS_ANGLE_ACTIVE"] == 2:
        stock_angle = -CS.lfa_alt["LKAS_ANGLE_CMD"]
        stock_cap = CS.lfa_alt["LKAS_ANGLE_MAX_TORQUE"]
        if isfinite(stock_angle) and isfinite(stock_cap) and 0 <= stock_cap <= 255:
          apply_angle, steering_authority = stock_angle, stock_cap
      pv5_handoff.reset()
      pv5_handoff.authority_limit = min(self.angle_max_torque, steering_authority)
    elif use_pv5_handoff:
      target = pv5_handoff.target(
        now_ns=now_nanos, adaptive_enabled=adaptive_recovery, guide_enabled=self.pv5_steer_direction_guide,
        # Keep the need to reconfirm low effort after rejecting a malformed command.
        active=handoff_lat_active if adaptive_recovery else CC.latActive,
        valid=(not invalid_handoff_inputs and model_valid and CS.out.canValid and not CS.out.canTimeout
               and not CS.out.steerFaultTemporary and not CS.out.steerFaultPermanent
               and CS.out.gearShifter == GearShifter.drive and speed > 0 and not CS.out.standstill
               and pv5_handoff.can_fresh(getattr(CS, "cp", None), now_nanos, 0xEA, "MDPS", "STEERING_ANGLE_2")),
        pressed=CS.out.steeringPressed, pre_override=pre_override_yield > 0, torque=driver_torque,
        raw_ratio=raw_torque_ratio, filtered_ratio=torque_ratio, wheel=wheel_angle,
        requested=requested_angle, limited=apply_angle, previous=previous_angle,
      )
      if target is not None and target != requested_angle:
        # Both bounds are calculated from the previous transmitted command.
        # Do not advance the limiter once for the model and again for handoff.
        apply_angle = apply_steer_angle_limits_physics(target, previous_angle, speed, wheel_angle, CC.latActive,
                                                     wheelbase, steer_ratio, self.params.ANGLE_LIMITS.STEER_ANGLE_MAX, CS.modelV2)
      steering_authority = pv5_handoff.authority(baseline=steering_authority, minimum=self.params.ANGLE_MIN_TORQUE,
                                                 maximum=self.angle_max_torque, wheel=wheel_angle, applied=apply_angle)

    yaw_trim_deg = 0.0
    if self.pv5_yaw_source is not None:
      # Assess ownership after all current-tick driver, OEM and recovery decisions.
      # A positive CAN yaw and steering wheel angle both denote a LEFT turn.
      yaw_left = self.pv5_yaw_source.read(now_nanos)
      allowed = (CC.latActive and model_valid and CS.out.canValid and not CS.out.canTimeout
                 and abs(apply_angle - requested_angle) <= 1e-6
                 and not (CS.out.steerFaultTemporary or CS.out.steerFaultPermanent or CS.out.steeringPressed)
                 and CS.out.gearShifter == GearShifter.drive and not CS.out.standstill and not CS.out.brakePressed
                 and not (CS.out.espActive or CS.out.espDisabled or CS.out.pv5WheelSlipActive)
                 and steering_authority == self.angle_max_torque and self.previous_steering_authority == self.angle_max_torque
                 and not (self.recovering_from_override or self.override_latched or pv5_handoff.engaged or pv5_handoff.hold_authority)
                 and self.steer_handover.state == "waiting" and not self.simple_steer_recovery.returning
                 and max(raw_torque_ratio, torque_ratio) < 0.6 and not pre_override_candidate
                 and not (camera_scc and hyundaicanfd.stock_emergency_steering(CS))
                 and 0 < CC.pv5YawTrackingMonoTime <= now_nanos and now_nanos - CC.pv5YawTrackingMonoTime <= 60_000_000
                 and pv5_handoff.can_fresh(getattr(CS, "cp", None), now_nanos, 0xEA, "MDPS", "STEERING_ANGLE_2")
                 and yaw_left is not None and len(CC.angularVelocity) == 3 and abs(degrees(CC.angularVelocity[2]) + yaw_left) <= 1.0)
      delta = self.pv5_yaw_tracking.update(now_ns=now_nanos, allowed=allowed,
                                           desired_rate=degrees(actuators.curvature * CS.out.vEgo),
                                           measured_rate=-yaw_left if yaw_left is not None else None,
                                           speed=CS.out.vEgo, headroom_deg=CC.pv5YawTrackingHeadroomDeg,
                                           direction_angle=requested_angle, wheelbase=wheelbase, steer_ratio=steer_ratio,
                                           sample_ns=self.pv5_yaw_source.sample_ns)
      if delta:
        # Use the same previous wire command. Never step the angle limiter twice.
        target = requested_angle + delta
        bounded_angle = apply_steer_angle_limits_physics(target, previous_angle, speed, wheel_angle, CC.latActive,
                                                         wheelbase, steer_ratio, self.params.ANGLE_LIMITS.STEER_ANGLE_MAX,
                                                         CS.modelV2)
        if abs(bounded_angle - target) <= 1e-6:
          # Reserve enough stock slew to withdraw the entire addition in one
          # tick at the current operating point. Otherwise *our own* last trim
          # can make a constant nominal target look rate-limited and rearm in
          # cycles. Both endpoints of this interval passed the forward limiter.
          back = apply_steer_angle_limits_physics(requested_angle, bounded_angle, speed, wheel_angle, CC.latActive,
                                                  wheelbase, steer_ratio, self.params.ANGLE_LIMITS.STEER_ANGLE_MAX,
                                                  CS.modelV2)
          applied_delta = bounded_angle - back
          self.pv5_yaw_tracking.offset = applied_delta
          apply_angle = requested_angle + applied_delta
          yaw_trim_deg = applied_delta
        else:
          self.pv5_yaw_tracking.reset()

    self.previous_steering_authority = min(self.angle_max_torque, steering_authority) if stock_emergency else steering_authority
    self.apply_angle_last = apply_angle

    # Hold torque with induced temporary fault when cutting the actuation bit
    torque_fault = CC.latActive and not apply_steer_req

    self.apply_torque_last = apply_torque

    # accel + longitudinal
    accel = clip_float(actuators.accel, CarControllerParams.ACCEL_MIN, CarControllerParams.ACCEL_MAX)
    scc_warning_baseline = accel
    stopping = actuators.longControlState == LongCtrlState.stopping
    set_speed_in_units = hud_control.setSpeed * (CV.MS_TO_KPH if CS.is_metric else CV.MS_TO_MPH)

    accel, scc_allowed = self._apply_scc_decel(CC, CS, now_nanos, accel)

    # HUD messages
    sys_warning, sys_state, left_lane_warning, right_lane_warning = process_hud_alert(CC.enabled, self.car_fingerprint,
                                                                                      hud_control)

    active_speed_decel = hud_control.activeCarrot == 3 and self.activeCarrot != 3 # 3: Speed Decel
    self.activeCarrot = hud_control.activeCarrot
    if active_speed_decel and self.speedCameraHapticEndFrame < 0: # 과속카메라 감속시작
      self.speedCameraHapticEndFrame = self.frame + (8.0 / DT_CTRL)  #8초간 켜줌.
    elif not active_speed_decel:
      self.speedCameraHapticEndFrame = -1

    if 0 <= self.speedCameraHapticEndFrame - self.frame < int(8.0 / DT_CTRL) and self.hapticFeedbackWhenSpeedCamera > 0:
      t = (self.frame - (self.speedCameraHapticEndFrame - int(8.0 / DT_CTRL))) * DT_CTRL

      for start, end in vibrate_intervals:
        if start <= t < end:
          left_lane_warning = right_lane_warning = self.hapticFeedbackWhenSpeedCamera
          break

    if self.frame >= self.speedCameraHapticEndFrame:
      self.speedCameraHapticEndFrame = -1

    if self.frame % self.blinking_frame == 0:
      self.blinking_signal = True
    elif self.frame % self.blinking_frame == self.blinking_frame / 2:
      self.blinking_signal = False



    can_sends = []

    # *** common hyundai stuff ***

    # tester present - w/ no response (keeps relevant ECU disabled)
    if (self.frame % 100 == 0 and not (self.CP.flags & HyundaiFlags.CANFD_CAMERA_SCC) and
        self.CP.openpilotLongitudinalControl and self.pedal_interceptor is None):
      # for longitudinal control, either radar or ADAS driving ECU
      addr, bus = 0x7d0, self.CAN.ECAN if self.CP.flags & HyundaiFlags.CANFD else 0
      if self.CP.flags & HyundaiFlags.CANFD_HDA2.value:
        addr, bus = 0x730, self.CAN.ECAN
      can_sends.append(make_tester_present_msg(addr, bus, suppress_response=True))

      # for blinkers
      if self.CP.flags & HyundaiFlags.ENABLE_BLINKERS:
        can_sends.append(make_tester_present_msg(0x7b1, self.CAN.ECAN, suppress_response=True))

    # CAN-FD platforms
    if self.CP.flags & HyundaiFlags.CANFD:
      hda2 = self.CP.flags & HyundaiFlags.CANFD_HDA2
      hda2_long = hda2 and self.CP.openpilotLongitudinalControl
      # steering control
      if camera_scc:
        can_sends.extend(hyundaicanfd.create_steering_messages_camera_scc(self.frame, self.packer, self.CP, self.CAN, CC, apply_steer_req, apply_torque, CS, apply_angle, steering_authority, angle_control))
      else:
        can_sends.extend(hyundaicanfd.create_steering_messages(self.packer, self.CP, self.CAN, CC.enabled, apply_steer_req, apply_torque, apply_angle, steering_authority, angle_control))

      # prevent LFA from activating on HDA2 by sending "no lane lines detected" to ADAS ECU
      if self.frame % 5 == 0 and hda2 and not camera_scc:
        can_sends.extend(hyundaicanfd.create_suppress_lfa(self.packer, self.CAN, CS))

      # LFA and HDA icons
      if self.frame % 5 == 0 and (not hda2 or hda2_long or camera_scc):
        can_sends.extend(hyundaicanfd.create_lfahda_cluster(
          self.packer, CS, self.CAN, CC.longActive, CC.latActive,
          suppress_camera_auto_disengage=bool(camera_scc and self.car_fingerprint in (
            CAR.GENESIS_GV70_1ST_GEN, CAR.KIA_SORENTO_HEV_4TH_GEN,
          )),
          dm_alert=hud_control.driverMonitoringAlert if (CS.adrv_0x161 is None or
                   (camera_scc and not self.CP.openpilotLongitudinalControl)) else 0,
        ))
        if not camera_scc:
          can_sends.extend(hyundaicanfd.create_lfa_icon_non_camera_scc(self.packer, CS, self.CAN, CC))

      # blinkers
      if hda2 and self.CP.flags & HyundaiFlags.ENABLE_BLINKERS:
        can_sends.extend(hyundaicanfd.create_spas_messages(self.packer, self.CAN, self.frame, CC.leftBlinker, CC.rightBlinker))

      if self.camera_scc_params in [2, 3]:
        self.canfd_toggle_adas(CC, CS)
      if self.CP.openpilotLongitudinalControl:
        hud_lateral = self.display_lead_lateral.update(getattr(CS, "radarState", None), getattr(CS, "modelV2", None))
        self.hyundai_jerk.make_jerk(self.CP, CS, accel, actuators, hud_control)
        self.hyundai_jerk.check_carrot_cruise(CC, CS, hud_control, stopping, accel, actuators.aTarget)

        if self.scc_decel_enabled and self.scc_decel_decision.active:
          self.hyundai_jerk.jerk_l = DECEL_JERK
          self.hyundai_jerk.jerk_u = min(self.hyundai_jerk.jerk_u, RELEASE_JERK)

        if True: #not camera_scc:
          can_sends.extend(hyundaicanfd.create_ccnc_messages(
            self.CP, self.packer, self.CAN, self.frame, CC, CS, hud_control, apply_angle,
            left_lane_warning, right_lane_warning, self.enable_corner_radar, stopping,
            self.canfd_debug, self.paddle_mode, hud_lateral=hud_lateral,
            pv5_display=self.pv5_ccnc_display, now_ns=now_nanos,
          ))
          if hda2:
            can_sends.extend(hyundaicanfd.create_adrv_messages(self.CP, self.packer, self.CAN, self.frame))
          else:
            can_sends.extend(hyundaicanfd.create_fca_warning_light(self.CP, self.packer, self.CAN, self.frame))
        if self.frame % 2 == 0:
          if self.CP.flags & HyundaiFlags.CAMERA_SCC.value:
            msg, self.accel_value_last = hyundaicanfd.create_acc_control_scc2(
              self.packer, self.CAN, CC.enabled, self.accel_value_last, accel, stopping, CC.cruiseControl.override,
              set_speed_in_units, hud_control, self.hyundai_jerk, CS, self.canfd_stopping, hud_lateral=hud_lateral,
              longitudinal_allowed=scc_allowed,
              gas_override_allowed=(self.scc_decel_enabled and not scc_allowed
                                    and scc_gas_allowed),
            )
            if msg is not None:
              can_sends.append(msg)
            if self.scc_decel_enabled:
              self.scc_decel_applied = self.scc_decel_decision if msg is not None and scc_allowed else Decision(0.0)
              self.scc_warning_applied = (capture_inputs(CS.cp_cam, self.scc_decel_source.observation, scc_warning_baseline)
                                          if self.scc_decel_applied.active else WarningInputs())
            can_sends.extend(hyundaicanfd.create_tcs_messages(self.packer, self.CAN, CS)) # for sorento SCC radar...
          else:
            msg, self.accel_value_last = hyundaicanfd.create_acc_control(
              self.packer, self.CAN, CC.enabled, self.accel_last, accel, stopping,
              CC.cruiseControl.override, set_speed_in_units, hud_control,
              self.hyundai_jerk.jerk_u, self.hyundai_jerk.jerk_l, CS, self.canfd_stopping,
              accel_value_last=self.accel_value_last,
            )
            can_sends.append(msg)
            self.accel_last = accel
      else:
        # button presses
        if self.camera_scc_params == 3: # camera scc but stock long
          send_button = self.make_spam_button(CC, CS)
          can_sends.extend(hyundaicanfd.forward_button_message(self.packer, self.CAN, self.frame, CS, send_button, self.MainMode_ACC_trigger, self.LFA_trigger))
        else:
          can_sends.extend(self.create_button_messages(CC, CS, use_clu11=False))
    else:
      if CS.lkas11 is not None:
        if self.lkas11_active:
          can_sends.append(hyundaican.create_lkas11(self.packer, self.frame, self.CP, apply_torque, apply_steer_req,
                                                    torque_fault, CS.lkas11, sys_warning, sys_state, CC.enabled,
                                                    hud_control.leftLaneVisible, hud_control.rightLaneVisible,
                                                    left_lane_warning, right_lane_warning, self.is_ldws_car,
                                                    dm_alert=hud_control.driverMonitoringAlert))
        self.lkas11_active = True

      if not self.CP.openpilotLongitudinalControl:
        can_sends.extend(self.create_button_messages(CC, CS, use_clu11=True))
      if self.CP.carFingerprint in CAN_GEARS["send_mdps12"] and CS.mdps12 is not None:  # send mdps12 to LKAS to prevent LKAS error
        can_sends.append(hyundaican.create_mdps12(self.packer, self.frame, CS.mdps12))

      casper_ev = self.CP.carFingerprint == CAR.HYUNDAI_CASPER_EV
      if self.frame % 2 == 0 and self.CP.openpilotLongitudinalControl and self.pedal_interceptor is None:
        self.hyundai_jerk.make_jerk(self.CP, CS, accel, actuators, hud_control)
        self.hyundai_jerk.check_carrot_cruise(CC, CS, hud_control, stopping, accel, actuators.aTarget)
        #jerk = 3.0 if actuators.longControlState == LongCtrlState.pid else 1.0
        use_fca = self.CP.flags & HyundaiFlags.USE_FCA.value
        if camera_scc:

          can_sends.extend(hyundaican.create_acc_commands_scc(self.packer, CC.enabled, accel, self.hyundai_jerk, int(self.frame / 2),
                                                          hud_control, set_speed_in_units, stopping,
                                                          CC.cruiseControl.override, casper_ev, CS, self.soft_hold_mode))
        else:
          can_sends.extend(hyundaican.create_acc_commands(self.packer, CC.enabled, accel, self.hyundai_jerk, int(self.frame / 2),
                                                hud_control, set_speed_in_units, stopping,
                                                CC.cruiseControl.override, use_fca, self.CP, CS, self.soft_hold_mode))


      # 20 Hz LFA MFA message
      if self.frame % 5 == 0 and self.CP.flags & HyundaiFlags.SEND_LFA.value:
        can_sends.append(hyundaican.create_lfahda_mfc(self.packer, CC, self.blinking_signal))

      # 5 Hz ACC options
      if self.frame % 20 == 0 and self.CP.openpilotLongitudinalControl and self.pedal_interceptor is None:
        if camera_scc:
          if CS.scc13 is not None:
            if casper_ev:
              #can_sends.append(hyundaican.create_acc_opt_copy(CS, self.packer))
              pass
          pass
        else:
          can_sends.extend(hyundaican.create_acc_opt(self.packer, self.CP))

      # 2 Hz front radar options
      if self.frame % 50 == 0 and self.CP.openpilotLongitudinalControl and not camera_scc and self.pedal_interceptor is None:
        can_sends.append(hyundaican.create_frt_radar_opt(self.packer))

    if self.pedal_interceptor is not None:
      pedal_active = (CC.longActive and not CS.pedal_interceptor_cruise_blocked and
                      not CS.pedal_interceptor_state.faulted and
                      not CC.cruiseControl.override and not CS.out.gasPressed and not CS.out.brakePressed)
      pedal_message = self.pedal_interceptor.update(self.frame, pedal_active, accel, CS.out.vEgo, hud_control.setSpeed)
      if pedal_message is not None:
        can_sends.append(pedal_message)

    new_actuators = actuators.as_builder()
    new_actuators.torque = apply_torque / self.params.STEER_MAX
    # torqueOutputCan reflects the steering authority value actually sent over CAN.
    # Torque-control platforms send the signed torque command, while angle-control
    # platforms send LKAS_ANGLE_MAX_TORQUE alongside the requested angle.
    new_actuators.torqueOutputCan = steering_authority if angle_control else apply_torque
    new_actuators.steeringAngleDeg = float(apply_angle)
    new_actuators.pv5YawTrackingEnabled = self.pv5_yaw_source is not None
    new_actuators.pv5YawTrimDeg = yaw_trim_deg
    new_actuators.accel = accel
    new_actuators.stopObjectActive = bool(self.canfd_stopping is not None and self.canfd_stopping.stop_object_active)
    new_actuators.pv5SccDecelEnabled = self.scc_decel_enabled
    new_actuators.pv5SccDecelActive = bool(self.scc_decel_enabled and self.scc_decel_decision.active and self.scc_decel_applied.active)
    new_actuators.pv5SccDecelSourceMonoTime = self.scc_decel_applied.source_stamp if new_actuators.pv5SccDecelActive else 0
    if new_actuators.pv5SccDecelActive:
      new_actuators.accel = self.scc_decel_applied.accel
      write_inputs(new_actuators, self.scc_warning_applied)

    self.frame += 1
    return new_actuators, can_sends


  def create_button_messages(self, CC: structs.CarControl, CS: CarState, use_clu11: bool):
    can_sends = []
    if CS.out.brakePressed or CS.out.brakeHoldActive or CS.out.parkingBrake:
      return can_sends
    if use_clu11:
      if CS.clu11 is None:
        return can_sends

      if CC.cruiseControl.cancel:
        can_sends.append(hyundaican.create_clu11(self.packer, self.frame, CS.clu11, Buttons.CANCEL, self.CP))
      elif False: #CC.cruiseControl.resume:
        # send resume at a max freq of 10Hz
        if (self.frame - self.last_button_frame) * DT_CTRL > 0.1:
          # send 25 messages at a time to increases the likelihood of resume being accepted
          can_sends.extend([hyundaican.create_clu11(self.packer, self.frame, CS.clu11, Buttons.RES_ACCEL, self.CP)] * 25)
          if (self.frame - self.last_button_frame) * DT_CTRL >= 0.15:
            self.last_button_frame = self.frame

      if self.last_button_frame != self.frame:
        send_button = self.make_spam_button(CC, CS)
        if send_button > 0:
          can_sends.append(hyundaican.create_clu11_button(self.packer, self.frame, CS.clu11, send_button, self.CP))

    else:

      # carrot.. 왜 alt_cruise_button는 값이 리스트일까?, 그리고 왜? 빈데이터가 들어오는것일까?
      if CS.cruise_buttons_msg is not None and self.CP.flags & HyundaiFlags.CANFD_ALT_BUTTONS:
        try:
          cruise_buttons_msg_values = {key: value[0] for key, value in CS.cruise_buttons_msg.items()}
        except: # IndexError:
          #print("IndexError....")
          cruise_buttons_msg_values = None
          self.cruise_buttons_msg_cnt += 1
        if cruise_buttons_msg_values is not None:
          self.cruise_buttons_msg_values = cruise_buttons_msg_values
          self.cruise_buttons_msg_cnt = 0

      if (self.frame - self.last_button_frame) * DT_CTRL > 0.25:
        # cruise cancel
        if CC.cruiseControl.cancel:
          if (self.frame - self.last_button_frame) * DT_CTRL > 0.1:
            print("cruiseControl.cancel222222")
            if self.CP.flags & HyundaiFlags.CANFD_ALT_BUTTONS:
              #can_sends.append(hyundaicanfd.create_acc_cancel(self.packer, self.CP, self.CAN, CS.scc_control))
              if self.cruise_buttons_msg_values is not None:
                can_sends.append(hyundaicanfd.alt_cruise_buttons(self.packer, self.CP, self.CAN, Buttons.CANCEL, self.cruise_buttons_msg_values, self.cruise_buttons_msg_cnt))

            else:
              for _ in range(20):
                can_sends.append(hyundaicanfd.create_buttons(self.packer, self.CP, self.CAN, CS.buttons_counter+1, Buttons.CANCEL))
            self.last_button_frame = self.frame

        # cruise standstill resume
        elif False: #CC.cruiseControl.resume:
          if self.CP.flags & HyundaiFlags.CANFD_ALT_BUTTONS:
            # TODO: resume for alt button cars
            pass
          else:
            for _ in range(20):
              can_sends.append(hyundaicanfd.create_buttons(self.packer, self.CP, self.CAN, CS.buttons_counter+1, Buttons.RES_ACCEL))
            self.last_button_frame = self.frame

      ## button 스패밍을 안했을때...
      if self.last_button_frame != self.frame:
        dat = self.canfd_speed_control_pcm(CC, CS, self.cruise_buttons_msg_values)
        if dat is not None:
          for _ in range(self.button_spam3):
            can_sends.append(dat)
          self.cruise_buttons_msg_cnt += 1

    return can_sends

  def canfd_toggle_adas(self, CC, CS):
    trigger_min = -200
    trigger_start = 6
    self.MainMode_ACC_trigger = max(trigger_min, self.MainMode_ACC_trigger - 1)
    self.LFA_trigger = max(trigger_min, self.LFA_trigger - 1)
    if CS.out.brakeHoldActive or CS.out.parkingBrake:
      self.MainMode_ACC_trigger = trigger_min
      return
    if self.MainMode_ACC_trigger == trigger_min and self.LFA_trigger == trigger_min:
      if CC.enabled and not CS.MainMode_ACC and CS.out.vEgo > 3.:
        self.MainMode_ACC_trigger = trigger_start
      elif CC.latActive and CS.LFA_ICON == 0:
        self.LFA_trigger = trigger_start

  def canfd_speed_control_pcm(self, CC, CS, cruise_buttons_msg_values):

    alt_buttons = True if self.CP.flags & HyundaiFlags.CANFD_ALT_BUTTONS else False

    if alt_buttons and cruise_buttons_msg_values is None:
      return None

    send_button = self.make_spam_button(CC, CS)
    if send_button > 0:
      if alt_buttons:
        return hyundaicanfd.alt_cruise_buttons(self.packer, self.CP, self.CAN, send_button, cruise_buttons_msg_values, self.cruise_buttons_msg_cnt)
      else:
        return hyundaicanfd.create_buttons(self.packer, self.CP, self.CAN, CS.buttons_counter+1, send_button)

    return None


  def make_spam_button(self, CC, CS):
    if CS.out.brakePressed or CS.out.brakeHoldActive or CS.out.parkingBrake:
      self.activateCruise = 0
      return 0

    hud_control = CC.hudControl
    set_speed_in_units = hud_control.setSpeed * (CV.MS_TO_KPH if CS.is_metric else CV.MS_TO_MPH)
    target = int(set_speed_in_units+0.5)
    current = int(CS.out.cruiseState.speed * (CV.MS_TO_KPH if CS.is_metric else CV.MS_TO_MPH) + 0.5)
    v_ego_kph = CS.out.vEgo * CV.MS_TO_KPH

    send_button = 0
    activate_cruise = False

    if CC.enabled:
      if not CS.out.cruiseState.enabled:
        if (hud_control.leadVisible or v_ego_kph > 10.0) and self.activateCruise == 0:
          send_button = Buttons.RES_ACCEL
          self.activateCruise = 1
          activate_cruise = True
      elif CC.cruiseControl.resume:
        send_button = Buttons.RES_ACCEL
      elif target < current and current>= 31 and self.speed_from_pcm != 1:
        send_button = Buttons.SET_DECEL
      elif target > current and current < 160 and self.speed_from_pcm != 1:
        send_button = Buttons.RES_ACCEL
    elif CS.out.activateCruise > 0: # Negative values request cancellation, never RES.
      if (hud_control.leadVisible or v_ego_kph > 10.0) and self.activateCruise == 0:
        self.activateCruise = 1
        send_button = Buttons.RES_ACCEL
        activate_cruise = True

    if CS.out.brakePressed or CS.out.gasPressed:
      self.activateCruise = 0

    if send_button == 0:
      self.button_spamming_count = 0
      self.prev_clu_speed = current
      return 0

    speed_diff = self.prev_clu_speed - current
    spamming_max = self.button_spam1
    if CS.cruise_buttons[-1] != Buttons.NONE:
      self.last_button_frame = self.frame
      self.button_wait = self.button_spam2
      self.button_spamming_count = 0
    elif abs(self.button_spamming_count) >= spamming_max or abs(speed_diff) > 0:
      self.last_button_frame = self.frame
      self.button_wait = self.button_spam2 if abs(self.button_spamming_count) >= spamming_max else 7
      self.button_spamming_count = 0

    self.prev_clu_speed = current
    send_button_allowed = (self.frame - self.last_button_frame) > self.button_wait
    #CC.debugTextCC = "{} speed_diff={:.1f},{:.0f}/{:.0f}, button={}, button_wait={}, count={}".format(
    #  send_button_allowed, speed_diff, target, current, send_button, self.button_wait, self.button_spamming_count)

    if send_button_allowed or activate_cruise or (CC.cruiseControl.resume and self.frame % 2 == 0):
      self.button_spamming_count = self.button_spamming_count + 1 if send_button == Buttons.RES_ACCEL else self.button_spamming_count - 1
      return send_button
    else:
      self.button_spamming_count = 0
    return 0

class HyundaiJerk:
  def __init__(self):
    self.params = Params()
    self.jerk = 0.0
    self.jerk_u = self.jerk_l = 0.0
    self.cb_upper = self.cb_lower = 0.0
    self.jerk_u_min = 0.5
    self.carrot_cruise = 1
    self.carrot_cruise_accel = 0.0
    self.accel_request_history = deque(maxlen=max(1, round(CANFD_JERK_ERROR_DELAY / DT_CTRL)))
    self.jerk_error_filter = MyMovingAverage(max(1, round(CANFD_JERK_ERROR_FILTER_TIME / DT_CTRL)), 0.0)

  def check_carrot_cruise(self, CC, CS, hud_control, stopping, accel, a_target):
    carrot_cruise_decel = self.params.get_float("CarrotCruiseDecel")
    carrot_cruise_atc_decel = self.params.get_float("CarrotCruiseAtcDecel")
    if carrot_cruise_atc_decel >= 0 and 0 < hud_control.atcDistance < 500:
      carrot_cruise_decel = max(carrot_cruise_decel, carrot_cruise_atc_decel)
    self.carrot_cruise = 0
    if CS.out.carrotCruise > 0 and not CC.cruiseControl.override:
      if CS.softHoldActive == 0 and not stopping:
        if CS.out.vEgo > 10/3.6:
          if carrot_cruise_decel < 0:
            if (a_target > -0.1 or accel > -0.1):
              self.carrot_cruise = 1
              self.carrot_cruise_accel = 0.0
          else:
            self.carrot_cruise = 2
            carrot_cruise = min(accel, -carrot_cruise_decel * 0.01)
            self.carrot_cruise_accel = max(carrot_cruise, self.carrot_cruise_accel - 1.0 * DT_CTRL) #  점진적으로 줄임.
    if self.carrot_cruise == 0:
      self.carrot_cruise_accel = CS.out.aEgo

  def make_jerk(self, CP, CS, accel, actuators, hud_control):
    canfd = bool(CP.flags & HyundaiFlags.CANFD)
    jerk_u_min = CANFD_JERK_UPPER_MIN if canfd else self.jerk_u_min
    if actuators.longControlState == LongCtrlState.stopping:
      self.jerk = jerk_u_min / 2 - CS.out.aEgo
    else:
      jerk = actuators.jerk if actuators.longControlState == LongCtrlState.pid else 0.0
      #a_error = actuators.aTarget - CS.out.aEgo
      self.jerk = jerk# + a_error

    jerk_max_l = CANFD_JERK_LIMIT_MAX
    jerk_max_u = jerk_max_l
    if actuators.longControlState == LongCtrlState.off:
      self.jerk_u = jerk_max_u
      self.jerk_l = jerk_max_l
      self.cb_upper = self.cb_lower = 0.0
      self.accel_request_history.clear()
      self.jerk_error_filter.set_all(0.0)
    else:
      if canfd:
        tracking_error = 0.0
        tracking_error_active = actuators.longControlState == LongCtrlState.pid and not CS.out.brakePressed and not CS.out.gasPressed
        if tracking_error_active:
          self.accel_request_history.append(float(accel))
          request_is_sustained = False
          if len(self.accel_request_history) == self.accel_request_history.maxlen:
            delayed_accel = self.accel_request_history[0]
            request_is_sustained = delayed_accel < -1.0 and accel < -1.0 and abs(accel - delayed_accel) < 0.5
            if request_is_sustained:
              # Only assist when measured deceleration is weaker than both the
              # current request and the delay-aligned request. The current-request
              # comparison makes the assist release promptly while aReq unwinds.
              tracking_error = min(CS.out.aEgo - delayed_accel, CS.out.aEgo - accel)
          # Require sustained measured under-deceleration before slowly enabling
          # feedforward. Release it immediately once the plan unwinds or the vehicle
          # meets/exceeds either request, avoiding a filtered braking tail.
          if request_is_sustained and self.jerk <= CANFD_JERK_RELEASE_THRESHOLD and tracking_error > 0.0:
            filtered_tracking_error = self.jerk_error_filter.process(tracking_error)
          else:
            filtered_tracking_error = self.jerk_error_filter.set_all(0.0)
        else:
          self.accel_request_history.clear()
          filtered_tracking_error = self.jerk_error_filter.set_all(0.0)

        self.jerk_u, self.jerk_l = calculate_canfd_jerk_limits(accel, self.jerk, filtered_tracking_error)
        self.cb_upper = self.cb_lower = 0.0
      else:
        self.jerk_u = min(max(self.jerk_u_min, self.jerk * 2.0), jerk_max_u)
        self.jerk_l = min(max(1.0, -self.jerk * 4.0), jerk_max_l)
        self.cb_upper = np.clip(0.9 + accel * 0.2, 0, 1.2)
        self.cb_lower = np.clip(0.8 + accel * 0.2, 0, 1.2)

