import ast
import math
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from openpilot.cereal import car
from openpilot.selfdrive.selfdrived.vehicle_faults import inhibit_faulted_controls


def run_lateral_gate(*, brand="tesla", supported=True, speed=0.0, stopped=True, min_speed=0.0,
                     active=True, always_lateral=False, lat_enabled=True, temporary_fault=False,
                     permanent_fault=False, gear="drive", can_valid=True, can_timeout=False, is_pv5=False,
                     passive=False, reboot=False, suspended=False, ready=True, park_blocking=False,
                     resume_ready=True, display=False):
  # Execute the production state_control path through its lateral gating call,
  # without starting hardware, IPC, model inference, or actuator controllers.
  path = Path(__file__).parents[1] / "controlsd.py"
  tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
  tree.body = [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.ClassDef))]
  controls_class = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "Controls")
  state_control = next(node for node in controls_class.body if isinstance(node, ast.FunctionDef) and node.name == "state_control")
  stop = next(i for i, node in enumerate(state_control.body)
              if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name) and node.targets[0].id == "actuators")
  state_control.body[stop:] = [ast.Return(value=ast.Name(id="CC", ctx=ast.Load()))]
  ast.fix_missing_locations(tree)
  namespace = {
    "math": math, "time": time, "car": car, "MIN_LATERAL_CONTROL_SPEED": 0.3,
    "inhibit_faulted_controls": inhibit_faulted_controls,
    "resolve_vehicle_model_steer_ratio": lambda *_args: 15.0,
    "lateral_vehicle_parameters": lambda sm, _cp: sm["liveParameters"],
  }
  exec(compile(tree, str(path), "exec"), namespace)
  controls = namespace["Controls"].__new__(namespace["Controls"])
  controls.CP = SimpleNamespace(brand=brand, steerAtStandstill=supported, minSteerSpeed=min_speed,
                               lateralTuning=SimpleNamespace(which=lambda: "angle"), passive=passive, openpilotLongitudinalControl=True)
  flags = {"AlwaysLateral": always_lateral, "ImpactDashcamReboot": reboot}
  controls.params = SimpleNamespace(get_float=lambda _key: 0.0, get_bool=flags.__getitem__)
  controls.is_vw_meb = False
  controls.is_real_pv5 = is_pv5
  if is_pv5:
    controls.pv5_steering_resume = SimpleNamespace(allow=lambda _sm, lat_active, _gear, _now: lat_active and resume_ready)
  controls.lateral_startup = SimpleNamespace(ready=ready, update=lambda *_args: ready)
  controls.VM = SimpleNamespace(update_geometry=lambda *_args: None, update_params=lambda *_args: None,
                                calc_curvature=lambda *_args: 0.0)
  state = car.CarState.new_message(vEgo=speed, standstill=stopped, gearShifter=gear, latEnabled=lat_enabled,
                                   steerFaultTemporary=temporary_fault, steerFaultPermanent=permanent_fault,
                                   canValid=can_valid, canTimeout=can_timeout)
  controls.sm = {
    "carState": state,
    "liveParameters": SimpleNamespace(stiffnessFactor=1.0, steerRatio=15.0, angleOffsetDeg=0.0, roll=0.0),
    "longitudinalPlan": SimpleNamespace(), "modelV2": SimpleNamespace(),
    "selfdriveState": SimpleNamespace(enabled=active, active=active, parkedDashcamBlocking=park_blocking),
    "onroadEvents": [],
  }
  controls.carrot_controls = SimpleNamespace(lat_suspend_control=lambda _state, lat_active: lat_active and not suspended)
  result = controls.state_control()
  return (str(result.pv5LateralState), result.latActive, result.longActive) if display else result.latActive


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
  assert run_lateral_gate(brand=brand, speed=5.1, stopped=False, min_speed=5.0)


@pytest.mark.parametrize("overrides,expected", [
  ({}, ("active", True, True)),
  ({"is_pv5": False}, ("unknown", True, True)),
  ({"active": False}, ("off", False, False)),  # Stored LFA intent outlives global disengagement.
  ({"active": False, "always_lateral": True}, ("active", True, False)),
  ({"active": False, "always_lateral": True, "stopped": True}, ("paused", False, False)),
  ({"active": False, "always_lateral": True, "suspended": True}, ("paused", False, False)),
  ({"active": False, "always_lateral": True, "gear": "park"}, ("off", False, False)),
  ({"active": False, "always_lateral": True, "gear": "reverse"}, ("off", False, False)),
  ({"active": False, "always_lateral": True, "park_blocking": True}, ("off", False, False)),
  ({"lat_enabled": False}, ("off", False, True)),  # Explicit switch-off leaves longitudinal on.
  ({"stopped": True}, ("paused", False, True)),
  ({"suspended": True}, ("paused", False, True)),
  ({"ready": False}, ("paused", False, True)),
  ({"resume_ready": False}, ("paused", False, True)),
  ({"temporary_fault": True}, ("paused", False, True)),
  ({"permanent_fault": True}, ("off", False, True)),
  ({"passive": True, "stopped": True}, ("off", False, True)),
  ({"reboot": True}, ("off", False, False)),
  ({"can_valid": False, "stopped": True}, ("unknown", False, True)),
  ({"can_timeout": True}, ("unknown", True, True)),
])
def test_pv5_lateral_display_uses_final_admission_without_changing_control(overrides, expected):
  settings = {"is_pv5": True, "brand": "hyundai", "speed": 10., "stopped": False, "display": True}
  assert run_lateral_gate(**(settings | overrides)) == expected


@pytest.mark.parametrize('speed,stopped,lat_enabled,expected', [
  (0., True, True, ('paused', False, False)),
  (0., True, False, ('off', False, False)),
  (0.35, False, True, ('active', True, False)),
  (0.35, False, False, ('off', False, False)),
])
def test_pv5_always_lateral_display_at_zero_without_comma_cruise(speed, stopped, lat_enabled, expected):
  assert run_lateral_gate(brand='hyundai', is_pv5=True, active=False, always_lateral=True,
                          speed=speed, stopped=stopped, lat_enabled=lat_enabled, display=True) == expected
