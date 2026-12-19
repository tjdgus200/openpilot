import ast
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from openpilot.cereal import car
from openpilot.selfdrive.controls.lib.lateral_mode import pv5_filter_delay, supports_pv5_smoothing
from openpilot.selfdrive.modeld.constants import ModelConstants, Plan


@pytest.fixture(scope='module')
def action_functions():
  # Execute the production numerical functions without initializing GPU or IPC.
  modeld = Path(__file__).parents[1] / 'modeld.py'
  helpers = modeld.parents[1] / 'controls/lib/drive_helpers.py'
  namespace = {
    'np': np, 'ModelConstants': ModelConstants, 'Plan': Plan,
    'log': SimpleNamespace(ModelDataV2=SimpleNamespace(Action=SimpleNamespace)),
    'DT_MDL': .05,
  }
  names = {'get_action_from_model', 'get_accel_from_plan', 'get_curvature_from_plan',
           'curv_from_psis', 'smooth_value', 'MIN_SPEED', 'LONG_SMOOTH_SECONDS', 'MIN_LAT_CONTROL_SPEED'}
  for source in (helpers, modeld):
    tree = ast.parse(source.read_text(encoding='utf8'))
    body = [node for node in tree.body if
            (isinstance(node, ast.FunctionDef) and node.name in names) or
            (isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id in names for t in node.targets))]
    exec(compile(ast.Module(body=body, type_ignores=[]), str(source), 'exec'), namespace)
  return SimpleNamespace(**namespace)


def run_action(functions, speed, lateral_accel, smoothing=0.):
  plan = np.zeros((1, ModelConstants.IDX_N, ModelConstants.PLAN_WIDTH))
  plan[0, :, Plan.VELOCITY][:, 0] = speed
  plan[0, :, Plan.T_FROM_CURRENT_EULER][:, 2] = np.asarray(ModelConstants.T_IDXS) * .02
  plan[0, :, Plan.ORIENTATION_RATE][:, 2] = .02
  output = {'plan': plan}
  if lateral_accel is not None:
    output['action'] = np.array([[lateral_accel, -.2]])
  previous = SimpleNamespace(desiredCurvature=.007, desiredAcceleration=.1, desiredVelocity=2.)
  return functions.get_action_from_model(output, previous, .3, .4, speed, smoothing, .05)


@pytest.mark.parametrize('speed', [.301, .5, 1., 1.5, 2., 2.499, 2.5, 3., 10., 30.])
@pytest.mark.parametrize('lateral_accel', [-.1, 0., .1])
@pytest.mark.parametrize('smoothing', [0., .3])
def test_action_curvature_speed_floor(action_functions, speed, lateral_accel, smoothing):
  result = run_action(action_functions, speed, lateral_accel, smoothing)
  target = lateral_accel / max(2.5, speed)**2
  expected = action_functions.smooth_value(target, .007, smoothing)
  assert result.desiredCurvature == pytest.approx(expected)
  assert result.desiredAcceleration == pytest.approx(action_functions.smooth_value(-.2, .1, .3))
  assert result.desiredVelocity == pytest.approx(action_functions.smooth_value(speed, 2., .3))
  assert result.shouldStop is False


@pytest.mark.parametrize('speed', [0., .1, .3])
@pytest.mark.parametrize('lateral_accel', [None, -.1, .1])
def test_standstill_retains_previous_curvature(action_functions, speed, lateral_accel):
  result = run_action(action_functions, speed, lateral_accel)
  assert result.desiredCurvature == .007
  assert result.shouldStop == (speed < .05)


@pytest.mark.parametrize('speed', [.301, .5, 1., 2., 2.5, 10.])
def test_plan_only_model_keeps_existing_conversion(action_functions, speed):
  result = run_action(action_functions, speed, None)
  assert result.desiredCurvature == pytest.approx(.02 / max(1., speed))
  assert result.desiredAcceleration == pytest.approx(action_functions.smooth_value(0., .1, .3))


def test_curvature_is_continuous_at_floor(action_functions):
  before = run_action(action_functions, 2.5 - 1e-8, .1).desiredCurvature
  after = run_action(action_functions, 2.5 + 1e-8, .1).desiredCurvature
  assert abs(after - before) < 1e-9


@pytest.fixture(scope='module')
def timing_code():
  # Match the existing CPU action tests. Run the actual producer's gate, dynamic
  # delay selection and inference input assembly without a camera or GPU.
  path = Path(__file__).parents[1] / 'modeld.py'
  main = next(n for n in ast.parse(path.read_text(encoding='utf8')).body if isinstance(n, ast.FunctionDef) and n.name == 'main')

  def sets(node, name):
    return isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in node.targets)

  [gate] = [n for n in main.body if sets(n, 'pv5_filter_supported')]
  [delay] = [n for n in ast.walk(main) if isinstance(n, ast.If) and any(sets(t, 'lat_delay_dynamic') for t in n.body)]
  [loop] = [n for n in ast.walk(main) if isinstance(n, ast.While) and any(sets(t, 'lat_action_t') for t in n.body)]
  begin = next(i for i, n in enumerate(loop.body) if sets(n, 'frame_delay'))
  end = next(i for i, n in enumerate(loop.body) if isinstance(n, ast.AnnAssign) and ast.unparse(n.target) == 'inputs')
  return compile(ast.Module(body=[gate, delay, *loop.body[begin:end+1]], type_ignores=[]), str(path), 'exec')


def action_times(code, ticks, *, manual=.3, live=.18, dynamic=.13, age=1_000_000, active=True, alive=True, valid=True,
                 demo=False, simulation=False, **vehicle):
  now = 1_000_000_000
  cp = car.CarParams.new_message(**dict(dict(brand='hyundai', carFingerprint='KIA_PV5', steerControlType='angle'), **vehicle))
  cc = car.CarControl.new_message(latActive=active, pv5LateralFilterCs=ticks)

  class Messages(dict):
    pass
  sm = Messages(carControl=cc, liveDelay=SimpleNamespace(lateralDelay=live))
  sm.valid, sm.alive, sm.logMonoTime = {'carControl': valid}, {'carControl': alive}, {'carControl': now - age}
  ns = dict(CP=cp, sm=sm, supports_pv5_smoothing=supports_pv5_smoothing, pv5_filter_delay=pv5_filter_delay,
            np=np, demo=demo, SIMULATION=simulation, time=SimpleNamespace(monotonic_ns=lambda: now),
            lat_smooth_seconds_dynamic=dynamic, custom_lat_delay=manual, long_delay=.345, DT_MDL=.05,
            vec_desire=None, traffic_convention=None)
  exec(code, ns)
  assert ns['lat_delay_dynamic'] == (manual or live) + dynamic
  lat, lon = ns['lat_action_t'], ns['long_action_t']
  np.testing.assert_array_equal(ns['inputs']['action_t'], np.array([lat, lon], np.float32))
  assert lon == pytest.approx(.42)
  return lat, lon


@pytest.mark.parametrize('manual', [0., .3])
@pytest.mark.parametrize('dynamic', [0., .13, .39, .6])
def test_exact_filter_time_added_once_to_manual_or_live_delay(timing_code, manual, dynamic):
  base = (manual or .18) + dynamic + .075
  for ticks in range(1, 31):
    lat, _ = action_times(timing_code, ticks, manual=manual, dynamic=dynamic)
    assert lat == pytest.approx(base + ticks * .01)


@pytest.mark.parametrize('fault', [
  dict(active=False), dict(valid=False), dict(alive=False), dict(age=-1), dict(age=200_000_001), dict(age=1_000_000_000),
  dict(demo=True), dict(simulation=True), dict(passive=True), dict(notCar=True), dict(brand='ford'),
  dict(carFingerprint='KIA_EV6'), dict(steerControlType='torque'),
])
def test_no_preview_on_invalid_feedback_or_ineligible_vehicle(timing_code, fault):
  assert action_times(timing_code, 13, **fault) == action_times(timing_code, 0)


def test_zero_legacy_and_out_of_range_do_not_advance(timing_code):
  for ticks in (car.CarControl.new_message().pv5LateralFilterCs, 31, 255):
    assert action_times(timing_code, ticks)[0] == pytest.approx(.505)
  assert action_times(timing_code, 13, age=200_000_000)[0] == pytest.approx(.635)


def test_plan_preview_uses_same_lateral_time_and_leaves_longitudinal_time_alone(timing_code, action_functions):
  plan = np.zeros((1, ModelConstants.IDX_N, ModelConstants.PLAN_WIDTH))
  t = np.asarray(ModelConstants.T_IDXS)
  plan[0, :, Plan.VELOCITY][:, 0] = 15. - t
  plan[0, :, Plan.T_FROM_CURRENT_EULER][:, 2] = .01 * t ** 2
  prev = SimpleNamespace(desiredCurvature=0., desiredAcceleration=.1, desiredVelocity=15.)
  outputs = []
  for ticks in (0, 13):
    lat, lon = action_times(timing_code, ticks)
    out = action_functions.get_action_from_model({'plan': plan}, prev, lat, lon, 15., 0., .05)
    assert out.desiredCurvature == pytest.approx(2 * np.interp(lat, t, .01 * t ** 2) / (15. * lat))
    outputs.append(out)
  assert outputs[1].desiredCurvature > outputs[0].desiredCurvature
  for attr in ('desiredAcceleration', 'desiredVelocity', 'shouldStop'):
    assert getattr(outputs[1], attr) == getattr(outputs[0], attr)
