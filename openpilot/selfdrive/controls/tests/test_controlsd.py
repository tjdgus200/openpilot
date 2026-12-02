import ast
import math
from numbers import Number
from pathlib import Path
from types import SimpleNamespace

import pytest

from openpilot.cereal import car, log


def run_lateral_gate(*, brand="tesla", supported=True, speed=0.0, stopped=True, min_speed=0.0,
                     active=True, always_lateral=False, lat_enabled=True, temporary_fault=False,
                     permanent_fault=False, gear="drive"):
  # Execute the production state_control path through its lateral gating call,
  # without starting hardware, IPC, model inference, or actuator controllers.
  path = Path(__file__).parents[1] / "controlsd.py"
  tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
  tree.body = [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.ClassDef))]
  namespace = {
    "math": math, "car": car, "MIN_LATERAL_CONTROL_SPEED": 0.3,
    "resolve_vehicle_model_steer_ratio": lambda *_args: 15.0,
    "lateral_vehicle_parameters": lambda sm, _cp: sm["liveParameters"],
  }
  exec(compile(tree, str(path), "exec"), namespace)
  controls = namespace["Controls"].__new__(namespace["Controls"])
  controls.CP = SimpleNamespace(brand=brand, steerAtStandstill=supported, minSteerSpeed=min_speed,
                               lateralTuning=SimpleNamespace(which=lambda: "angle"))
  controls.params = SimpleNamespace(get_float=lambda _key: 0.0, get_bool=lambda _key: always_lateral)
  controls.is_vw_meb = False
  controls.lateral_startup = SimpleNamespace(ready=True, update=lambda *_args: True)
  controls.VM = SimpleNamespace(update_geometry=lambda *_args: None, update_params=lambda *_args: None,
                                calc_curvature=lambda *_args: 0.0)
  state = car.CarState.new_message(vEgo=speed, standstill=stopped, gearShifter=gear, latEnabled=lat_enabled,
                                   steerFaultTemporary=temporary_fault, steerFaultPermanent=permanent_fault)
  controls.sm = {
    "carState": state,
    "liveParameters": SimpleNamespace(stiffnessFactor=1.0, steerRatio=15.0, angleOffsetDeg=0.0, roll=0.0),
    "longitudinalPlan": SimpleNamespace(), "modelV2": SimpleNamespace(),
    "selfdriveState": SimpleNamespace(enabled=active, active=active, parkedDashcamBlocking=False),
  }

  class ReachedLateralGate(Exception):
    pass

  result = []

  def capture(_state, lat_active):
    result.append(lat_active)
    raise ReachedLateralGate

  controls.carrot_controls = SimpleNamespace(lat_suspend_control=capture)
  with pytest.raises(ReachedLateralGate):
    controls.state_control()
  return result[0]


@pytest.mark.parametrize("active,always_lateral", [(True, False), (False, True)])
def test_tesla_can_steer_at_true_standstill(active, always_lateral):
  assert run_lateral_gate(active=active, always_lateral=always_lateral)


@pytest.mark.parametrize('active,always_lateral,expected', [(False, False, False), (True, False, True), (False, True, True)])
def test_toyota_lateral_selection_requires_engagement_or_always_lateral(active, always_lateral, expected):
  assert run_lateral_gate(brand='toyota', speed=15.0, stopped=False, active=active, always_lateral=always_lateral) == expected


@pytest.mark.parametrize("brand", ["tesla", "ford", "volkswagen", "psa", "hyundai"])
@pytest.mark.parametrize("speed,min_speed", [(0.1, 0.0), (0.25, 0.0), (4.9, 5.0), (5.0, 5.0)])
def test_moving_cars_still_obey_minimum_lateral_speed(brand, speed, min_speed):
  assert not run_lateral_gate(brand=brand, speed=speed, min_speed=min_speed, stopped=False)


@pytest.mark.parametrize("brand", ["ford", "volkswagen", "psa", "hyundai"])
def test_standstill_exception_does_not_change_other_brands(brand):
  assert not run_lateral_gate(brand=brand)


@pytest.mark.parametrize("override", [
  {"supported": False}, {"active": False}, {"lat_enabled": False},
  {"temporary_fault": True}, {"permanent_fault": True},
  {"active": False, "always_lateral": True, "gear": "park"},
  {"active": False, "always_lateral": True, "gear": "reverse"},
  {"active": False, "always_lateral": True, "gear": "neutral"},
])
def test_standstill_preserves_engagement_fault_and_gear_gates(override):
  assert not run_lateral_gate(**override)


@pytest.mark.parametrize("brand", ["tesla", "ford", "volkswagen", "psa", "hyundai"])
def test_lateral_control_remains_available_above_minimum_speed(brand):
  assert run_lateral_gate(brand=brand, speed=5.1, min_speed=5.0, stopped=False)


def run_yaw_headroom(*, direction=1, toggle=True, supported=True, start_curvature=None, target_curvature=0.003, fault=None):
  import numpy as np

  from opendbc.car.vehicle_model import VehicleModel
  from openpilot.common.constants import CV
  from openpilot.common.realtime import DT_CTRL
  from openpilot.selfdrive.controls.lib.drive_helpers import clip_curvature
  from openpilot.selfdrive.controls.lib.latcontrol_angle import LatControlAngle
  from openpilot.selfdrive.controls.lib.lateral_readiness import live_parameters_ready

  now = 50_000_000_000
  path = Path(__file__).parents[1] / "controlsd.py"
  tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
  tree.body = [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.ClassDef))]
  namespace = {
    "math": math, "car": car, "log": log, "np": np, "CV": CV, "DT_CTRL": DT_CTRL, "Number": Number,
    "MIN_LATERAL_CONTROL_SPEED": 0.3, "clip_curvature": clip_curvature,
    "time": SimpleNamespace(monotonic_ns=lambda: now),
    "LaneChangeState": log.LaneChangeState, "LaneChangeDirection": log.LaneChangeDirection,
    "live_parameters_ready": live_parameters_ready,
    "resolve_vehicle_model_steer_ratio": lambda learned, *_args: learned,
    "ACTUATOR_FIELDS": tuple(car.CarControl.Actuators.schema.fields),
  }
  exec(compile(tree, str(path), "exec"), namespace)
  controls = namespace["Controls"].__new__(namespace["Controls"])
  controls.CP = SimpleNamespace(brand="hyundai", minSteerSpeed=0.0, openpilotLongitudinalControl=False,
                               steerLimitTimer=0.8, mass=2200., rotationalInertia=3300., wheelbase=3.,
                               centerToFront=1.2, steerRatioRear=0., steerRatio=15.,
                               tireStiffnessFront=100_000., tireStiffnessRear=130_000.,
                               lateralTuning=SimpleNamespace(which=lambda: "angle"))
  controls.params = SimpleNamespace(get_float=lambda _key: 0.0,
                                    get_bool=lambda key: key == "Pv5YawTrackingAssist" and toggle)
  controls.pv5_yaw_supported = supported
  controls.is_vw_meb = False
  controls.lateral_startup = SimpleNamespace(update=lambda *_args: True)
  controls.VM = VehicleModel(controls.CP)
  controls.LaC = LatControlAngle(controls.CP, None)
  controls.steer_limited_by_safety = False
  controls.carrot_controls = SimpleNamespace(lat_suspend_control=lambda _state, active: active)
  controls.LoC = SimpleNamespace(reset=lambda: None, update=lambda *_args: (0., 0., 0.), long_control_state="off")
  controls.CI = SimpleNamespace(get_pid_accel_limits=lambda *_args: (-1., 1.))
  controls.lateral_started = True
  desired = direction * target_curvature
  controls.desired_curvature = desired if start_curvature is None else start_curvature
  speed = 12.
  pose_time = 49.8 if fault == "stale_pose" else 50.01 if fault == "future_pose" else 49.98
  model_time = 49.8 if fault == "stale_model" else 49.98
  controls.calibrated_pose = SimpleNamespace(angular_velocity=SimpleNamespace(
    yaw=math.nan if fault == "bad_yaw" else 0.0, yaw_std=0.1,
  ))

  class Subscription(dict):
    frame = 49 if fault == "before_poll" else 50
    recv_frame = {"longitudinalPlan": 50}
    recv_time = {"livePose": pose_time, "modelV2": model_time}
    logMonoTime = {"livePose": now - (250_000_000 if fault == "buffered_pose" else 25_000_000),
                   "modelV2": now - (250_000_000 if fault == "buffered_model" else 25_000_000)}
    seen = {"liveParameters": True}

    def all_checks(self, services):
      return fault != "unhealthy_pose" or "livePose" not in services

  params = SimpleNamespace(stiffnessFactor=1.0, steerRatio=15.0, angleOffsetDeg=1.2, roll=0.03,
                           angleOffsetValid=True, steerRatioValid=True, stiffnessFactorValid=True,
                           valid=True, sensorValid=fault != "bad_params", posenetValid=True)
  controls.sm = Subscription(
    carState=car.CarState.new_message(vEgo=speed, gearShifter="drive", latEnabled=True,
                                     canValid=fault != "can_invalid", steeringPressed=fault == "pressed"),
    liveParameters=params, longitudinalPlan=SimpleNamespace(), onroadEvents=[], radarState=None,
    selfdriveState=SimpleNamespace(active=fault != "inactive", enabled=True, parkedDashcamBlocking=False),
    modelV2=SimpleNamespace(meta=SimpleNamespace(laneChangeState=log.LaneChangeState.off),
                            action=SimpleNamespace(desiredCurvature=desired)),
    lateralPlan=SimpleNamespace(useLaneLines=False, curvatures=[]), carrotMan=SimpleNamespace(vTurnSpeed=0.0),
    livePose=SimpleNamespace(inputsOK=True, sensorsOK=True, posenetOK=True,
                             angularVelocityDevice=SimpleNamespace(valid=fault != "unqualified_gyro")),
    liveCalibration=SimpleNamespace(calStatus=log.LiveCalibrationData.Status.uncalibrated
                                     if fault == "uncalibrated" else log.LiveCalibrationData.Status.calibrated),
  )
  previous = controls.desired_curvature
  command, _ = controls.state_control()
  return command, controls.VM, params, previous, now


@pytest.mark.parametrize("direction", [-1, 1])
def test_pv5_yaw_request_keeps_stock_angle_and_respects_curvature_headroom(direction):
  from openpilot.selfdrive.controls.lib.drive_helpers import clip_curvature

  command, vm, lp, previous, now = run_yaw_headroom(direction=direction)
  baseline, *_ = run_yaw_headroom(direction=direction, toggle=False)
  assert command.actuators.to_dict() == baseline.actuators.to_dict()
  assert baseline.pv5YawTrackingHeadroomDeg == baseline.pv5YawTrackingMonoTime == 0
  assert command.pv5YawTrackingMonoTime == now
  assert 0 < command.pv5YawTrackingHeadroomDeg <= 1
  speed = 12.
  nominal_curvature = command.actuators.curvature
  assert nominal_curvature * direction > 0
  adjusted_angle = command.actuators.steeringAngleDeg - direction * command.pv5YawTrackingHeadroomDeg
  actual = -vm.calc_curvature(math.radians(adjusted_angle - lp.angleOffsetDeg), speed, lp.roll)
  outer, _ = clip_curvature(speed, previous, nominal_curvature + direction * 0.1 / speed ** 2, lp.roll)
  assert 0 < direction * (actual - nominal_curvature) <= direction * (outer - nominal_curvature) + 1e-8


def test_pv5_yaw_request_has_no_headroom_when_stock_jerk_limit_is_used():
  command, *_ = run_yaw_headroom(start_curvature=0., target_curvature=0.05)
  assert command.actuators.curvature > 0
  assert command.pv5YawTrackingHeadroomDeg == command.pv5YawTrackingMonoTime == 0


@pytest.mark.parametrize("fault", ["inactive", "before_poll", "can_invalid", "pressed", "uncalibrated", "bad_params",
                                  "stale_pose", "future_pose", "stale_model", "buffered_pose", "buffered_model",
                                  "unhealthy_pose", "unqualified_gyro", "bad_yaw"])
def test_pv5_yaw_request_fails_closed(fault):
  command, *_ = run_yaw_headroom(fault=fault)
  assert command.pv5YawTrackingHeadroomDeg == command.pv5YawTrackingMonoTime == 0


def test_pv5_yaw_request_never_polls_or_publishes_when_vehicle_is_unsupported():
  command, *_ = run_yaw_headroom(supported=False)
  assert command.pv5YawTrackingHeadroomDeg == command.pv5YawTrackingMonoTime == 0
