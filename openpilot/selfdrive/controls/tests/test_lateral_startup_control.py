import ast
import math
import time
from functools import partial
from numbers import Number
from pathlib import Path
from types import SimpleNamespace as NS

import numpy as np
import pytest

from openpilot.cereal import car, log
from openpilot.common.realtime import DT_CTRL
from openpilot.common.constants import CV
from opendbc.car.vehicle_model import VehicleModel
from opendbc.car.interfaces import CarInterfaceBase
from openpilot.selfdrive.controls.lib.carrot_cruise import candidate as carrot_cruise_candidate, decel_only, uses_steering
from openpilot.selfdrive.selfdrived.vehicle_faults import inhibit_faulted_controls
from openpilot.selfdrive.controls.lib.drive_helpers import clip_curvature, get_lag_adjusted_curvature, laneless_curvature_smooth_tau
from openpilot.selfdrive.controls.lib.latcontrol import MIN_LATERAL_CONTROL_SPEED
from openpilot.selfdrive.controls.lib.parallax_steering import ParallaxSteering
from openpilot.selfdrive.controls.lib.latcontrol_angle import LatControlAngle
from openpilot.selfdrive.controls.lib.latcontrol_torque import LatControlTorque
from openpilot.selfdrive.controls.lib.lateral_readiness import LateralStartupGate, Pv5SteeringResumeGate, lateral_vehicle_parameters
from openpilot.selfdrive.controls.lib.steer_ratio import resolve_vehicle_model_steer_ratio
from openpilot.selfdrive.controls.tests.test_lateral_readiness import Messages


def control_fixture(monotonic=time.monotonic, candidate=carrot_cruise_candidate):
  # Execute the complete production state_control and actual torque controller,
  # replacing only IPC/settings, the longitudinal loop and hardware construction.
  path = Path(__file__).parents[1] / 'controlsd.py'
  tree = ast.parse(path.read_text(encoding='utf8'))
  cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'Controls')
  names = {'lateral_control_allowed', 'state_control'}
  nodes = [n for n in tree.body + cls.body if isinstance(n, ast.FunctionDef) and n.name in names]
  ns = {'math': math, 'time': NS(monotonic=monotonic, monotonic_ns=lambda: round(monotonic() * 1e9)),
        'np': np, 'Number': Number, 'car': car, 'DT_CTRL': DT_CTRL, 'CV': CV,
        'MIN_LATERAL_CONTROL_SPEED': MIN_LATERAL_CONTROL_SPEED, 'LaneChangeState': log.LaneChangeState,
        'LaneChangeDirection': log.LaneChangeDirection, 'ACTUATOR_FIELDS': tuple(car.CarControl.Actuators.schema.fields),
        'carrot_cruise_candidate': candidate,
        'decel_only': decel_only, 'uses_steering': uses_steering,
        'inhibit_faulted_controls': inhibit_faulted_controls,
        'clip_curvature': clip_curvature, 'get_lag_adjusted_curvature': get_lag_adjusted_curvature,
        'laneless_curvature_smooth_tau': laneless_curvature_smooth_tau,
        'resolve_vehicle_model_steer_ratio': resolve_vehicle_model_steer_ratio,
        'lateral_vehicle_parameters': lateral_vehicle_parameters,
        'cloudlog': NS(error=lambda msg: pytest.fail(msg))}
  exec(compile(ast.Module(body=nodes, type_ignores=[]), str(path), 'exec'), ns)
  cp = car.CarParams.new_message(brand='hyundai', steerRatio=12.81, wheelbase=2.84, mass=1600,
                                 rotationalInertia=2700, centerToFront=1.136,
                                 tireStiffnessFront=100000, tireStiffnessRear=100000)
  torque = cp.lateralTuning.init('torque')
  torque.kp = 1.0
  torque.ki = 0.1
  torque.kf = 1.0
  torque.latAccelFactor = 2.963873863
  torque.friction = 0.07813665
  torque.useSteeringAngle = True
  cp = cp.as_reader()
  ci = NS(use_nnff=False, use_nnff_lite=False,
          torque_from_lateral_accel=lambda: partial(CarInterfaceBase.torque_from_lateral_accel_linear, None),
          get_pid_accel_limits=lambda *args: (-3.0, 2.0))
  sm = Messages()
  sm.update(longitudinalPlan=NS(), radarState=NS(), carrotMan=NS(vTurnSpeed=100), liveDelay=NS(lateralDelay=0.1))
  sm.frame = 1
  sm.recv_frame = {'longitudinalPlan': 1}
  sm['carState'].gearShifter = 'drive'
  sm['carState'].latEnabled = True
  settings = {'AlwaysLateral': True, 'SteerRatioRate': 88, 'CustomSR': 0, 'LatSmoothSec': 13}
  params = NS(get_float=lambda k: float(settings.get(k, 0)), get_int=lambda k: int(settings.get(k, 0)),
              get_bool=lambda k: bool(settings.get(k, False)))
  control = NS(CP=cp, CI=ci, sm=sm, params=params, VM=VehicleModel(cp), LaC=LatControlTorque(cp, ci),
               px_steering=None, lead_entry=None,
               LoC=NS(reset=lambda: None, update=lambda *args, entry_accel=None, entry_radar_fresh=False: (0.0, 0.0, 0.0), long_control_state='off'),
               carrot_controls=NS(lat_suspend_control=lambda cs, active: active), is_vw_meb=False, is_real_pv5=False,
               desired_curvature=0.0, lateral_startup=LateralStartupGate(), lateral_started=False,
               steer_limited_by_safety=False, pv5_steering_resume=None, pv5_scc_supported=False, pv5_accel_guard=None)
  return control, lambda: ns['state_control'](control)


@pytest.mark.parametrize('fault', ['pandaCanFault', 'stockSccFault', 'stockSccLeadFrozen', 'stockSccLeadUnavailable', 'stockFcaFault'])
def test_confirmed_vehicle_fault_blocks_always_lateral_in_full_control_loop(fault):
  control, step = control_fixture()
  control.sm['selfdriveState'].enabled = control.sm['selfdriveState'].active = True
  step()
  control.sm['onroadEvents'] = [log.OnroadEvent.new_message(name=fault)]
  cc, _ = step()
  assert not cc.enabled and not cc.latActive and not cc.longActive
  assert cc.actuators.torque == 0


@pytest.mark.parametrize('enabled', [False, True])
def test_full_control_loop_waits_only_for_first_readiness(enabled):
  control, step = control_fixture()
  sm = control.sm
  sm['selfdriveState'].enabled = sm['selfdriveState'].active = enabled
  live = sm['liveParameters']
  sm['liveParameters'] = log.LiveParametersData.new_message()
  sm.seen['liveParameters'] = sm.seen['modelV2'] = False
  for _ in range(1500):  # longer than either initialization timeout
    cc, state = step()
    assert not cc.latActive and cc.actuators.torque == 0
    assert control.VM.sR == pytest.approx(12.81 * 0.88, rel=1e-6)
    assert abs(control.curvature) < 0.01
  sm['liveParameters'] = live
  sm.seen['liveParameters'] = sm.seen['modelV2'] = True
  control.desired_curvature = -0.15  # previous geometry/activation must not leak through
  cc, state = step()
  assert cc.latActive
  assert math.isfinite(cc.actuators.torque)
  assert abs(cc.actuators.curvature - control.curvature) < 0.001
  control.LaC.pid.i = 0.8
  sm.alive['modelV2'] = False
  cc, state = step()
  assert cc.latActive and control.LaC.pid.i > 0.7
  # Neither disengagement nor later invalidity rearms startup or nominal fallback.
  sm['carState'].latEnabled = False
  sm.valid['liveParameters'] = False
  live.steerRatio = 15.5
  cc, _ = step()
  assert not cc.latActive
  assert control.VM.sR == pytest.approx(15.5 * 0.88, rel=1e-6)
  assert control.LaC.pid.i > 0.7
  sm['carState'].latEnabled = True
  control.desired_curvature = 0.01
  cc, _ = step()
  assert cc.latActive and control.lateral_startup.ready
  assert cc.actuators.curvature > 0.005  # no new measured-curvature reset on reengagement


def test_parked_dashcam_recovery_blocks_always_lateral_with_startup_already_latched():
  control, step = control_fixture()
  control.lateral_startup.ready = True
  selfdrive = control.sm['selfdriveState']
  assert not selfdrive.parkedDashcamRequested and not selfdrive.active
  assert step()[0].latActive
  selfdrive.parkedDashcamBlocking = True
  blocked, _ = step()
  assert not blocked.latActive and blocked.actuators.torque == 0
  selfdrive.parkedDashcamBlocking = False
  assert step()[0].latActive


def test_normal_torque_reset_preserves_existing_integral_and_nn_history():
  control, _ = control_fixture()
  from collections import deque
  lac = control.LaC
  lac.use_nnff = True
  for name in ('lateral_accel_desired_deque', 'roll_deque', 'error_deque'):
    setattr(lac, name, deque([100.0] * 30, maxlen=30))
  lac.pid.i = 0.8
  lac.reset()
  assert lac.pid.i == 0.8
  assert len(lac.roll_deque) == len(lac.error_deque) == len(lac.lateral_accel_desired_deque) == 30


@pytest.mark.parametrize('always_lateral', [False, True])
def test_new_entry_rechecks_after_park_and_preserves_ongoing_lateral_and_longitudinal(always_lateral):
  now = [1_000_000_000]
  control, step = control_fixture(monotonic=lambda: now[0] / 1e9)
  control.pv5_steering_resume = Pv5SteeringResumeGate()
  cp = control.CP.as_builder()
  cp.carFingerprint = 'KIA_PV5'
  cp.steerControlType = 'angle'
  cp.lateralTuning.init('pid')
  cp.openpilotLongitudinalControl = True
  control.CP = cp.as_reader()
  control.LaC = LatControlAngle(control.CP, control.CI)
  control.params.get_bool = lambda k: k == 'AlwaysLateral' and always_lateral
  sm = control.sm
  sm.logMonoTime = {}
  state = sm['selfdriveState']
  state.enabled = True
  state.active = not always_lateral
  state.pv5ParkedResumeMonoTime = now[0]

  def advance():
    now[0] += 50_000_000
    sm.logMonoTime.update(selfdriveState=now[0], liveParameters=now[0])
    cc, angle = step()
    assert cc.longActive
    assert cc.latActive == angle.active
    if not cc.latActive:
      assert cc.actuators.steeringAngleDeg == sm['carState'].steeringAngleDeg
    return cc.latActive

  for i in range(6):
    assert advance() == (i == 5)
    assert control.pv5_steering_resume.waiting == (i < 5)
  # The incident's invalidity appeared well after a healthy initial resume.
  for _ in range(1040):
    assert advance()
  sm['liveParameters'].valid = sm['liveParameters'].angleOffsetValid = False
  assert advance()
  sm['carState'].latEnabled = False
  assert not advance()
  sm['carState'].latEnabled = True
  assert not advance() and control.pv5_steering_resume.waiting
  sm['liveParameters'].valid = sm['liveParameters'].angleOffsetValid = True
  for i in range(6):
    assert advance() == (i == 5)


@pytest.mark.parametrize('meb', [False, True])
@pytest.mark.parametrize('active,lane,points', [(False, True, True), (True, False, True), (True, True, False), (True, True, True)])
def test_lane_tuning_reads_only_when_used_and_remains_live(active, lane, points, meb):
  control, step = control_fixture()
  control.lateral_startup.ready = True
  control.is_vw_meb = meb
  control.calibrated_pose = None
  control.meb_curvature_pid = NS(reset=lambda: None, update=lambda *a, **kw: 0.)
  reads = []
  original = control.params.get_float
  control.params.get_float = lambda key: (reads.append(key), original(key))[1]
  control.sm['carState'].latEnabled = active
  plan = control.sm['lateralPlan']
  plan.useLaneLines = lane
  if points:
    plan.psis = [0.] * 17
    plan.curvatures = [0.001] * 17
    plan.distances = list(range(17))
  for _ in range(2):
    reads.clear()
    step()
    for key in ('LatSmoothSec', 'SteerActuatorDelay'):
      assert reads.count(key) == int(active and lane and points)
    assert 'SteerRatioRate' in reads and 'CustomSR' in reads


@pytest.mark.parametrize('v,target,prev,expected', [
  (30.0 / 3.6, 0.001, 0.001, 0.10), (25., 0.001, 0.001, 0.10),
  (3., -0.002, 0.001, 0.26), (3., 0.020, 0.005, 0.10), (3., 0.002, -0.020, 0.10),
  ((3. + 30. / 3.6) / 2., -0.0105, 0., 0.14),
])
def test_laneless_smoothing_speed_and_both_curvatures(v, target, prev, expected):
  assert laneless_curvature_smooth_tau(v, target, prev) == pytest.approx(expected)


@pytest.mark.parametrize('pv5,tau', [(False, 0.10), (True, 0.26)])
def test_laneless_smoothing_applied_only_in_pv5_control_loop(pv5, tau):
  control, step = control_fixture()
  control.is_real_pv5 = pv5
  control.lateral_startup.ready = control.lateral_started = True
  control.sm['carState'].vEgo = 3.0
  control.sm['modelV2'].action.desiredCurvature = 0.001
  cc, _ = step()
  assert cc.latActive
  assert cc.actuators.curvature == pytest.approx(0.001 * (1 - math.exp(-DT_CTRL / tau)))


@pytest.mark.parametrize('pv5', [False, True])
@pytest.mark.parametrize('driver_pressed', [False, True])
def test_parallax_steering_yield_uses_existing_stock_path(pv5, driver_pressed):
  def execute(candidate):
    control, step = control_fixture(candidate=candidate)
    control.is_real_pv5 = pv5
    control.px_steering = ParallaxSteering() if pv5 else None
    control.lateral_startup.ready = control.lateral_started = True
    control.sm['carState'].steeringPressed = driver_pressed
    action = control.sm['modelV2'].action
    action.parallaxMode = 2
    action.desiredCurvature, action.parallaxCurvature = .0002, .0003
    command, _ = step()
    assert command.latActive
    return command, control.parallax_steering_active

  stock, _ = execute(lambda *_: None)
  actual, steering_active = execute(lambda sm, *_: sm['modelV2'].action)
  assert actual.actuators.parallaxActive  # lateral yield does not change longitudinal selection
  assert steering_active == (not pv5 or not driver_pressed)
  if steering_active:
    assert actual.actuators.curvature > stock.actuators.curvature
  else:
    assert actual.actuators.curvature == stock.actuators.curvature
