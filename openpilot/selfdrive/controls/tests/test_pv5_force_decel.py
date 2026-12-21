"""PV5 forceDecel admission and real ACC obstacle construction, no CAN or device."""
from types import SimpleNamespace as NS

import numpy as np
import pytest

from openpilot.cereal import log
from openpilot.selfdrive.controls.lib.longitudinal_mpc_lib.long_mpc import LongitudinalMpc, N
from openpilot.selfdrive.controls.lib.longitudinal_planner import get_coast_accel, pv5_force_decel
from openpilot.selfdrive.test.longitudinal_maneuvers.plant import _PlantCarrot


class Inputs(dict):
  pass


NOW = 2_000_000_000


@pytest.fixture
def sample():
  cp = NS(carFingerprint='KIA_PV5', brand='hyundai', notCar=False, passive=False, openpilotLongitudinalControl=True)
  sm = Inputs(controlsState=NS(forceDecel=True), carControl=NS(longActive=True), selfdriveState=NS(active=True, enabled=True),
              carState=NS(vEgo=20., canValid=True, canTimeout=False, gearShifter='drive', gasPressed=False,
                          brakePressed=False, parkingBrake=False, brakeHoldActive=False, softHoldActive=0))
  sm.valid = dict.fromkeys(sm, True)
  sm.alive = dict.fromkeys(sm, True)
  sm.logMonoTime = dict.fromkeys(sm, NOW)
  return cp, sm


@pytest.mark.parametrize('key,value', [('brand', 'other'), ('carFingerprint', 'other'), ('notCar', True),
                                       ('passive', True), ('openpilotLongitudinalControl', False)])
def test_scope(sample, key, value):
  cp, sm = sample
  setattr(cp, key, value)
  assert not pv5_force_decel(cp, sm, NOW)


@pytest.mark.parametrize('key', ['carState', 'carControl', 'selfdriveState', 'controlsState'])
@pytest.mark.parametrize('fault', ['invalid', 'dead', 'missing', 'future', 'stale'])
def test_transient_fault_and_recovery(sample, key, fault):
  cp, sm = sample
  assert pv5_force_decel(cp, sm, NOW + 150_000_000)
  if fault == 'missing':
    del sm.logMonoTime[key]
  elif fault == 'invalid':
    sm.valid[key] = False
  elif fault == 'dead':
    sm.alive[key] = False
  else:
    sm.logMonoTime[key] = NOW + 1 if fault == 'future' else NOW - 150_000_001
  assert not pv5_force_decel(cp, sm, NOW)
  sm.valid[key] = sm.alive[key] = True
  sm.logMonoTime[key] = NOW
  assert pv5_force_decel(cp, sm, NOW)
  sm['controlsState'].forceDecel = False
  assert not pv5_force_decel(cp, sm, NOW)


@pytest.mark.parametrize('key,value', [('canValid', False), ('canTimeout', True), ('gearShifter', 'reverse'),
                                       ('vEgo', float('nan')), ('vEgo', -1.), ('gasPressed', True),
                                       ('brakePressed', True), ('parkingBrake', True), ('brakeHoldActive', True),
                                       ('softHoldActive', 1), ('enabled', False), ('active', False), ('longActive', False)])
def test_admission(sample, key, value):
  cp, sm = sample
  obj = next(obj for obj in sm.values() if hasattr(obj, key))
  setattr(obj, key, value)
  assert not pv5_force_decel(cp, sm, NOW)


def solve(*, coast=None, target=0., nav=25., stop=1000., reset=False, tesla=None, speed=20., lead=False, initial_accel=0.):
  carrot = _PlantCarrot()
  carrot.mode, carrot.jerk_factor = 'acc', 1.
  carrot.v_cruise, carrot.stop_dist = nav, stop
  radar = log.RadarState.new_message()
  if lead:
    radar.leadOne.status = True
    radar.leadOne.dRel = 40.
    radar.leadOne.vLead = radar.leadOne.vLeadK = 16.
    radar.leadOne.aLeadTau = 1.5
  mpc = LongitudinalMpc()
  mpc.set_accel_limits(-2., 1.)
  mpc.set_cur_state(speed, initial_accel)
  mpc.update(carrot, reset, radar, target, *(np.zeros(N+1) for _ in range(4)),
             tesla_stop_distance=tesla, pv5_coast_accel=coast)
  assert carrot.v_cruise == nav and carrot.stop_dist == stop
  assert mpc.solution_status == 0 and np.isfinite(mpc.a_solution).all()
  return mpc


@pytest.mark.parametrize('kwargs', [dict(target=25.), dict(nav=0.), dict(nav=5.), dict(reset=True),
                                    dict(tesla=60.), dict(speed=0., nav=0.)])
def test_no_change_to_limits_and_lower_targets(kwargs):
  stock = solve(**kwargs)
  forced = solve(coast=get_coast_accel(0.), **kwargs)
  np.testing.assert_array_equal(forced.params, stock.params)


@pytest.mark.parametrize('kwargs', [{}, dict(lead=True), dict(stop=70.)])
def test_never_raise_the_controlling_obstacle(kwargs):
  stock = solve(**kwargs)
  forced = solve(coast=get_coast_accel(0.), **kwargs)
  np.testing.assert_array_equal(forced.params[:, :2], stock.params[:, :2])
  assert np.all(forced.params[:, 2] <= stock.params[:, 2])
  if not kwargs:
    assert forced.params[-1, 2] < stock.params[-1, 2]
    assert forced.a_solution[1] < stock.a_solution[1]


def test_force_decel_at_rest_rejects_a_positive_cruise_ramp():
  # A request to accelerate from rest differs from an existing zero-speed hold.
  stock = solve(speed=0., nav=25.)
  forced = solve(speed=0., nav=25., coast=get_coast_accel(0.))
  np.testing.assert_array_equal(forced.params[:, :2], stock.params[:, :2])
  assert forced.params[-1, 2] < stock.params[-1, 2]
  np.testing.assert_allclose(forced.params[:, 2], forced.params[0, 2])
  assert forced.a_solution[1] <= stock.a_solution[1]


def test_positive_accel_ceiling_and_release():
  stock = solve(initial_accel=0.8)
  forced = solve(initial_accel=0.8, coast=get_coast_accel(0.))
  np.testing.assert_array_equal(forced.params[:, 0], stock.params[:, 0])
  assert np.all((0. <= forced.params[:, 1]) & (forced.params[:, 1] <= stock.params[:, 1]))
  assert forced.params[-1, 1] == 0. < stock.params[-1, 1]
  assert np.all(forced.params[:, 2] <= stock.params[:, 2])
  assert forced.a_solution[1] < stock.a_solution[1]
  carrot = _PlantCarrot()
  carrot.mode, carrot.jerk_factor, carrot.v_cruise = 'acc', 1., 25.
  forced.set_cur_state(20., 0.8)
  forced.update(carrot, False, log.RadarState.new_message(), 25., *(np.zeros(N+1) for _ in range(4)))
  assert forced.solution_status == 0
  np.testing.assert_array_equal(forced.params[:, :2], stock.params[:, :2])


@pytest.mark.parametrize('kwargs', [dict(nav=5.), dict(reset=True), dict(target=25.), dict(tesla=60.)])
def test_positive_accel_preserves_excluded_cases(kwargs):
  stock = solve(initial_accel=0.8, **kwargs)
  forced = solve(initial_accel=0.8, coast=get_coast_accel(0.), **kwargs)
  np.testing.assert_array_equal(forced.params, stock.params)


@pytest.mark.parametrize('kwargs,source', [(dict(lead=True), 'lead0'), (dict(stop=70.), 'e2e')])
@pytest.mark.parametrize('accel', [-0.7, 0., 0.8])
def test_non_cruise_source_retains_original_plan(kwargs, source, accel):
  stock = solve(initial_accel=accel, **kwargs)
  forced = solve(initial_accel=accel, coast=get_coast_accel(0.), **kwargs)
  assert stock.source == forced.source == source
  np.testing.assert_array_equal(forced.params, stock.params)
  np.testing.assert_array_equal(forced.a_solution, stock.a_solution)
