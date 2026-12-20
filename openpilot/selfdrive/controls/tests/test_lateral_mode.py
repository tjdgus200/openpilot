"""Shared steering selector, model frame validity, and the actual state_control target path."""
import math
from types import SimpleNamespace as NS

import pytest

from openpilot.cereal import car, log
from openpilot.selfdrive.car.parallax_auto import CROSSING, CURVE, SECTION, STOPPED_LEAD
from openpilot.selfdrive.controls.lib.drive_helpers import clip_curvature
from openpilot.selfdrive.controls.lib.latcontrol_angle import LatControlAngle
from openpilot.selfdrive.controls.lib.latcontrol_pid import LatControlPID
from openpilot.selfdrive.controls.lib.lateral_mode import ModelLateral, read_lateral_mode
from openpilot.selfdrive.controls.tests.test_lateral_startup_control import control_fixture


@pytest.mark.parametrize("brand", ["hyundai", "honda", "gm", "tesla", "ford", "volkswagen", "toyota"])
@pytest.mark.parametrize("long_active", [True, False])
def test_startup_choice_is_not_tied_to_longitudinal_control(brand, long_active):
  cp = NS(brand=brand, openpilotLongitudinalControl=long_active, notCar=False, passive=False)
  for value in (None, 0, 1, 2, 3, "2", 2., True, b'2'):
    params = NS(get=lambda key: value if key == "LateralControlMode" else None)
    assert read_lateral_mode(cp, params) == (2 if type(value) is int and value == 2 else 1)
    for key in ('notCar', 'passive'):
      setattr(cp, key, True)
      assert read_lateral_mode(cp, params) == 1
      setattr(cp, key, False)
  assert log.ControlsState.new_message().lateralControlMode == 1
  assert not log.ControlsState.new_message().modelLateralActive


def fixture(kind='torque', native=True):
  stamp = [1_000_000_000]
  ctrl, step = control_fixture(lambda: stamp[0] * 1e-9)
  sm = ctrl.sm
  sm.logMonoTime = {}
  sm['selfdriveState'].enabled = sm['selfdriveState'].active = True
  ctrl.model_lat = ModelLateral() if native else None
  if kind in ('angle', 'meb'):
    ctrl.LaC = LatControlAngle(ctrl.CP, ctrl.CI)
    if kind == 'meb':
      ctrl.is_vw_meb = True
      ctrl.calibrated_pose = None
      ctrl.meb_curvature_pid = NS(reset=lambda: None, update=lambda *a, **kw: kw['feedforward'])
  if kind == 'pid':
    cp = ctrl.CP.as_builder()
    pid = cp.lateralTuning.init('pid')
    pid.kpBP, pid.kpV, pid.kiBP, pid.kiV, pid.kf = [0.], [.1], [0.], [.01], .0001
    ctrl.CP = cp.as_reader()
    ctrl.CI.get_steer_feedforward_function = lambda: lambda angle, speed: angle * speed ** 2
    ctrl.LaC = LatControlPID(ctrl.CP, ctrl.CI)

  def frame(target, gap=50_000_000):
    stamp[0] += gap
    md = sm['modelV2']
    md.frameId += 1
    md.timestampEof = stamp[0] - 40_000_000
    md.action.desiredCurvature = target
    sm.logMonoTime.update(modelV2=stamp[0] - 1_000_000, carState=stamp[0])
    return step()[0]
  return ctrl, step, frame


@pytest.mark.parametrize('kind', ['angle', 'torque', 'pid', 'meb'])
@pytest.mark.parametrize('lanes', [True, False])
def test_raw_target_before_shared_limit_and_original_controller(kind, lanes):
  ctrl, step, frame = fixture(kind)
  plan = ctrl.sm['lateralPlan']
  plan.useLaneLines, plan.mpcSolutionValid = lanes, True
  plan.curvatures, plan.psis, plan.distances = [-.002]*17, [-.01]*17, list(range(17))
  assert not frame(.001).latActive
  cc = frame(.001)
  assert cc.latActive and not ctrl.lanefull_mode_enabled
  prev = ctrl.desired_curvature
  cc = frame(.01)
  expected, _ = clip_curvature(16., prev, .01, 0.)
  assert ctrl.desired_curvature == pytest.approx(expected)
  assert ctrl.desired_curvature < .01
  assert abs(cc.actuators.torque) <= 1.
  assert step()[0].latActive
  ctrl.sm['carState'].steerFaultTemporary = True
  assert not frame(.001).latActive
  ctrl.sm['carState'].steerFaultTemporary = False
  ctrl.sm['carState'].latEnabled = False
  assert not frame(.001).latActive


def test_lane_plan_and_raw_model_can_request_opposite_directions():
  outputs = []
  for native in (False, True):
    ctrl, step, frame = fixture('angle', native)
    plan = ctrl.sm['lateralPlan']
    plan.useLaneLines, plan.mpcSolutionValid = True, True
    plan.curvatures, plan.psis, plan.distances = [-.002]*17, [-.01]*17, list(range(17))
    for _ in range(20):
      cc = frame(.001)
      for _ in range(4):
        cc = step()[0]
    assert cc.latActive and ctrl.lanefull_mode_enabled != native
    outputs.append(ctrl.desired_curvature)
  assert outputs[0] < 0 and outputs[1] == pytest.approx(.001)


@pytest.mark.parametrize('bad', ['gap', 'replayed', 'duplicate', 'future', 'stale', 'can', 'missing', 'nan', 'infinite', 'range'])
@pytest.mark.parametrize("mode", [2, 3])
def test_bad_frame_cannot_steer_and_recovery_requires_fresh_frames(bad, mode):
  ctrl, step, frame = fixture("angle")
  ctrl.model_lat = ModelLateral(mode)
  ctrl.params.get = lambda key: 13
  sm = ctrl.sm
  frame(.001)
  assert frame(.001).latActive
  md = sm['modelV2']
  if bad == 'gap':
    assert not frame(.001, 220_000_000).latActive
    assert frame(.001).latActive
    return
  if bad == 'replayed':
    sm.logMonoTime['modelV2'] -= 1
  elif bad == 'duplicate':
    sm.logMonoTime['modelV2'] += 1
  elif bad == 'future':
    md.timestampEof = sm.logMonoTime['carState'] + 1
  elif bad == 'stale':
    md.timestampEof -= 200_000_000
  elif bad == 'can':
    sm['carState'].canTimeout = True
  elif bad == 'missing':
    sm['modelV2'] = log.ModelDataV2.new_message(frameId=md.frameId, timestampEof=md.timestampEof)
  else:
    md.action.desiredCurvature = {'nan': float('nan'), 'infinite': float('inf'), 'range': .3}[bad]
  cc = step()[0]
  assert not cc.latActive and cc.actuators.torque == 0.
  sm['modelV2'] = md
  sm['carState'].canTimeout = False
  assert not frame(.001).latActive
  assert frame(.001).latActive


def test_model_clock_after_suspend_requalifies_and_rejects_bad_ages():
  ctrl, _, frame = fixture(native=False)
  sm, gate = ctrl.sm, ModelLateral()

  def sample(offset, *, camera_age=40_000_000, message_age=1_000_000):
    frame(.001)
    now = sm.logMonoTime['carState']
    sm.logMonoTime['modelV2'] = now - message_age
    sm['modelV2'].timestampEof = now + offset - camera_age
    return gate.observe(sm, now, now + offset)

  assert sample(0) is None
  assert sample(0) == pytest.approx(.001)
  suspend = 90_000_000_000
  assert sample(suspend) is None
  assert sample(suspend) == pytest.approx(.001)
  for camera_age, message_age in ((-1, 0), (200_000_001, 1), (40_000_000, -1), (40_000_000, 41_000_000)):
    assert sample(suspend, camera_age=camera_age, message_age=message_age) is None
    assert sample(suspend) is None
    assert sample(suspend) == pytest.approx(.001)


@pytest.mark.parametrize("mode", [2, 3])
def test_requested_mode_is_distinct_from_active_steering(mode):
  from openpilot.selfdrive.controls.tests.test_controlsd_publish import publish_fixture

  ctrl, sent, publish = publish_fixture('hyundai', 0, True)
  ctrl.model_lat = ModelLateral(mode)
  publish()
  with log.Event.from_bytes(sent['controlsState'].to_bytes()) as msg:
    assert msg.controlsState.lateralControlMode == mode
    assert not msg.controlsState.modelLateralActive
    assert msg.controlsState.longitudinalControlMode == 1


def test_smoothed_native_requires_real_pv5_angle_and_exact_mode():
  cp = car.CarParams.new_message(brand='hyundai', carFingerprint='KIA_PV5', steerControlType='angle')
  for value in (1, 2, 3, 4, "3", 3., True, None):
    assert read_lateral_mode(cp, NS(get=lambda key: value)) == (value if type(value) is int and value in (2, 3) else 1)
  for key, value in (('brand', 'ford'), ('carFingerprint', 'KIA_EV6'), ('steerControlType', 'torque'),
                     ('notCar', True), ('passive', True)):
    other = cp.as_reader().as_builder()
    setattr(other, key, value)
    assert read_lateral_mode(other, NS(get=lambda key: 3)) == 1


@pytest.mark.parametrize('value', [*range(1, 31), 0, 31, None, "13", True, 5.5, float('nan')])
def test_model_output_gets_exactly_one_extra_fixed_filter_then_shared_limits(value):
  ctrl, step, frame = fixture('angle')
  ctrl.model_lat = ModelLateral(3)
  ctrl.is_real_pv5 = True
  plan = ctrl.sm['lateralPlan']
  plan.useLaneLines, plan.mpcSolutionValid = True, True
  plan.curvatures, plan.psis, plan.distances = [-.01] * 17, [-.01] * 17, list(range(17))
  reads = []
  ctrl.params.get = lambda k: (reads.append(k), value)[1]
  tau = .01 * (value if type(value) is int and 1 <= value <= 30 else 13)
  initial = frame(.0001)
  assert not initial.latActive and not initial.pv5LateralFilterCs and not reads
  prev = ctrl.curvature  # first lateral activation starts from measured curvature
  for i, raw in enumerate((.0001, .0001, -.0001, .03, -.03)):
    cc = step()[0] if i == 1 else frame(raw)
    assert cc.latActive and not ctrl.lanefull_mode_enabled
    assert cc.pv5LateralFilterCs == round(tau * 100)
    target = ctrl.sm['modelV2'].action.desiredCurvature
    expected = target + (prev - target) * math.exp(-.01 / tau)
    prev, _ = clip_curvature(16., prev, expected, 0.)
    assert ctrl.desired_curvature == pytest.approx(prev, abs=1e-12)
    assert cc.actuators.curvature == pytest.approx(prev)
  assert reads == ['LatSmoothSec']


def test_filter_time_is_live_only_in_smoothed_mode_and_has_no_hidden_curvature():
  gate = ModelLateral(3)
  values = iter([1, 30])
  params = NS(get=lambda name: next(values))
  assert ModelLateral().control_target(.01, .001, params, 2) == .01
  assert gate.control_target(.01, 0., params, 2) == pytest.approx(.01 * (1 - math.exp(-1)))
  assert gate.control_target(0., 0., params, 26) == 0.
  assert gate.filter_cs == 1
  assert gate.control_target(-.01, 0., params, 27) == pytest.approx(-.01 * (1 - math.exp(-1 / 30)))
  assert gate.filter_cs == 30


@pytest.mark.parametrize('mode', [1, 2, 3])
def test_filter_delay_is_sent_only_during_active_smoothed_steering(mode):
  ctrl, step, frame = fixture('angle', native=mode != 1)
  ctrl.is_real_pv5 = True
  ctrl.params.get = lambda key: 13
  if mode != 1:
    ctrl.model_lat = ModelLateral(mode)
  frame(.001)
  active = frame(.001)
  assert active.latActive
  with car.CarControl.from_bytes(active.to_bytes()) as cc:
    assert cc.pv5LateralFilterCs == (13 if mode == 3 else 0)
  ctrl.sm['carState'].steerFaultTemporary = True
  paused = step()[0]
  assert not paused.latActive and not paused.pv5LateralFilterCs


@pytest.mark.parametrize('lateral_mode', [1, 2, 3])
@pytest.mark.parametrize(('mode', 'section', 'steers'), [
  (1, 0, False), (2, 0, True), (3, SECTION, True), (3, CROSSING, True),
  (3, CURVE, False), (3, STOPPED_LEAD, False),
])
def test_pv5_parallax_steering_priority_and_fallback(lateral_mode, mode, section, steers):
  ctrl, step, frame = fixture('angle', native=False)
  cp = ctrl.CP.as_builder()
  cp.carFingerprint, cp.steerControlType, cp.openpilotLongitudinalControl = 'KIA_PV5', 'angle', True
  cp.lateralTuning.init('pid')
  ctrl.CP = cp.as_reader()
  ctrl.LaC = LatControlAngle(ctrl.CP, ctrl.CI)
  ctrl.is_real_pv5 = True
  ctrl.model_lat = ModelLateral(lateral_mode) if lateral_mode != 1 else None
  ctrl.params.get = lambda key: 13
  ctrl.params.get_int = lambda key: mode if key == 'CarrotCruiseMode' else 0
  sm = ctrl.sm
  cs = sm['carState']
  cs.steeringAngleDeg = 0.
  sm['longitudinalPlan'] = log.LongitudinalPlan.new_message()
  sm.valid['longitudinalPlan'] = sm.alive['longitudinalPlan'] = True
  # The fixture stubs the longitudinal PID. A deceleration-only section has no steering authority.
  ctrl.LoC.parallax_trim = 0.
  frame(0.)
  assert frame(0.).latActive
  sm.logMonoTime['longitudinalPlan'] = sm.logMonoTime['carState']
  cs.carrotCruise, cs.parallaxAutoState = int(mode != 3), section
  action = sm['modelV2'].action
  action.parallaxMode, action.parallaxSection = mode, section
  action.parallaxAcceleration = -.6
  action.parallaxCurvature = .01 if steers else 0.

  # Opposite targets expose both a missing PX takeover and a spurious one.
  cc = frame(-.001)
  assert cc.latActive and cc.longActive
  assert cc.actuators.parallaxActive == (section not in (CURVE, STOPPED_LEAD))
  if steers:
    limited, _ = clip_curvature(cs.vEgo, 0., .01, 0.)
    assert cc.actuators.curvature == pytest.approx(limited)
    assert cc.actuators.steeringAngleDeg < 0
  else:
    assert cc.actuators.curvature < 0 and cc.actuators.steeringAngleDeg > 0
  assert cc.pv5LateralFilterCs == (13 if lateral_mode == 3 and not steers else 0)

  sm.logMonoTime['longitudinalPlan'] -= 300_000_000
  fallback = step()[0]
  assert fallback.latActive and not fallback.actuators.parallaxActive
  assert fallback.actuators.curvature < cc.actuators.curvature
  assert fallback.pv5LateralFilterCs == (13 if lateral_mode == 3 else 0)

  sm.logMonoTime['longitudinalPlan'] = sm.logMonoTime['carState']
  cs.steerFaultTemporary = True
  blocked = step()[0]
  assert not blocked.latActive and blocked.actuators.steeringAngleDeg == cs.steeringAngleDeg
