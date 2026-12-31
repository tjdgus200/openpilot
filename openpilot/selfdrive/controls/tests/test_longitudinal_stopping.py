"""Baseline stop-intent timing and same-cycle publication."""
import ast
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from openpilot.selfdrive.controls.lib.carrot_cruise import decel_only
from openpilot.selfdrive.controls.lib.drive_helpers import get_accel_from_plan
from openpilot.selfdrive.controls.lib.cruise_coasting import CruiseCoastingPlan
from openpilot.selfdrive.carrot.signal_stop_prepare import PrepareAccel


@pytest.mark.parametrize('threshold', [.07, .5])
def test_stop_waits_for_normal_action_horizon(threshold):
  # The removed preview used to request a stop on this approaching trajectory.
  times = np.array([0., .25, .5, 1., 1.25, 1.5, 2.25, 2.5])
  speeds = np.array([.6, .55, .34, .08, 0., 0., 0., 0.])
  accels = np.array([-.5, -.5, -.5, -.2, 0., 0., 0., 0.])
  _, should_stop, _, _ = get_accel_from_plan(speeds, accels, times, action_t=.25, vEgoStopping=threshold)
  assert not should_stop
  _, should_stop, _, _ = get_accel_from_plan(speeds, accels, times, action_t=1.25, vEgoStopping=threshold)
  assert should_stop


@pytest.mark.parametrize('mode', ['acc', 'blended'])
@pytest.mark.parametrize('mpc_stop', [False, True])
@pytest.mark.parametrize('model_stop', [False, True])
def test_planner_uses_current_mpc_or_model_stop_without_early_override(mode, mpc_stop, model_stop):
  path = Path(__file__).resolve().parents[1] / 'lib/longitudinal_planner.py'
  tree = ast.parse(path.read_text(encoding='utf-8'))
  update = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == 'update')
  start = next(i for i, n in enumerate(update.body) if isinstance(n, ast.If)
               and any(isinstance(x, ast.Assign) and any(ast.unparse(t) == 'self.output_should_stop' for t in x.targets)
                       for x in n.body))
  planner = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'LongitudinalPlanner')
  cls = ast.ClassDef(name='LongitudinalPlanner', bases=[], keywords=[], decorator_list=[],
                     body=[n for n in planner.body if getattr(n, 'name', None) in
                           ('update', 'update_coasting', 'apply_signal_stop_prepare', 'apply_signal_start_guard')])
  cls_module = ast.fix_missing_locations(ast.Module(body=[cls], type_ignores=[]))
  scope = {'time': time}
  exec(compile(cls_module, str(path), 'exec'), scope)
  state = scope['LongitudinalPlanner']()
  state.mpc = SimpleNamespace(mode=mode)
  state.longitudinal_assist = None
  state._pv5_lead_margin = None
  state.j_desired_trajectory = [0.]
  state.coasting_percent = 0
  state.coasting = CruiseCoastingPlan()
  state._signal_prepare_time = state._signal_prepare_previous = None
  state.dt = .05
  state._signal_prepare_accel = PrepareAccel()
  ns = {'self': state, 'output_should_stop_mpc': mpc_stop, 'output_should_stop_e2e': model_stop,
        'output_a_target_mpc': -.3, 'output_a_target_e2e': -.5, 'output_a_target_base': -.3,
        'output_v_target_mpc': .6, 'output_v_target_now_e2e': .4, 'sm': {'carState': SimpleNamespace(aEgo=0.)},
        'carrot': SimpleNamespace(prepare_decision=None, start_decision=None), 'v_cruise_kph': 45, 'v_cruise': 12.5,
        'reset_state': False, 'force_slow_decel': False, 'coasting_turn_blocked': False,
        'cutin_predecel_limit': None, 'v_ego': 10}
  exec(compile(ast.Module(body=update.body[start:], type_ignores=[]), str(path), 'exec'), ns)
  assert state.output_should_stop == (mpc_stop if mode == 'acc' else mpc_stop or model_stop)


def test_controlsd_publishes_new_longitudinal_state_in_same_cycle():
  path = Path(__file__).resolve().parents[1] / 'controlsd.py'
  tree = ast.parse(path.read_text(encoding='utf-8'))
  method = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)
                and any(isinstance(x, ast.Assign) and isinstance(x.value, ast.Call)
                        and ast.unparse(x.value.func) == 'self.LoC.update' for x in n.body))
  start = next(i for i, n in enumerate(method.body) if isinstance(n, ast.Assign)
               and isinstance(n.value, ast.Call) and ast.unparse(n.value.func) == 'self.LoC.update')
  end = next(i for i in range(start, len(method.body)) if isinstance(method.body[i], ast.Assign)
             and any(ast.unparse(t) == 'actuators.accel' for t in method.body[i].targets))
  control = SimpleNamespace(long_control_state='pid')
  def update(*args, entry_accel, entry_radar_fresh):
    assert entry_accel is None and not entry_radar_fresh
    control.long_control_state = 'stopping'
    return -.5, -.5, 0.
  control.update = update
  actuators = SimpleNamespace(longControlState='pid')
  ns = {'self': SimpleNamespace(LoC=control, model_selected=False, pv5_accel_guard=None, sm={'radarState': None}), 'CC': SimpleNamespace(longActive=True),
        'CS': None, 'long_plan': None, 'pid_accel_limits': None, 't_since_plan': 0., 'actuators': actuators,
        'parallax': None, 'entry': None, 'radar_fresh': False, 'decel_only': decel_only}
  exec(compile(ast.Module(body=method.body[start:end+1], type_ignores=[]), str(path), 'exec'), ns)
  assert actuators.longControlState == 'stopping'
  assert actuators.accel == -.5
