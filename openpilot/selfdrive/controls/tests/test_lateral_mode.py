"""Shared steering selector, model frame validity, and the actual state_control target path."""
from types import SimpleNamespace as NS

import pytest

from openpilot.cereal import log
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
def test_bad_frame_cannot_steer_and_recovery_requires_fresh_frames(bad):
  ctrl, step, frame = fixture()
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


def test_requested_mode_is_distinct_from_active_steering():
  from openpilot.selfdrive.controls.tests.test_controlsd_publish import publish_fixture

  ctrl, sent, publish = publish_fixture('hyundai', 0, True)
  ctrl.model_lat = ModelLateral()
  publish()
  with log.Event.from_bytes(sent['controlsState'].to_bytes()) as msg:
    assert msg.controlsState.lateralControlMode == 2
    assert not msg.controlsState.modelLateralActive
    assert msg.controlsState.longitudinalControlMode == 1
