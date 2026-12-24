"""PC coverage of Standard Carrot stop/go from supplied MPC horizons to SCC fields.

The MPC solver, CAN packer, ECU and physical brake response are outside this test.
"""
import ast
import copy
import json
import math
from numbers import Number
import os
from pathlib import Path
import runpy
from types import SimpleNamespace as NS
import unittest


REPO = Path(os.environ.get("PV5_STOCK_TEST_ROOT", Path(__file__).resolve().parents[4]))
CONTROL = Path("openpilot/selfdrive/controls/lib")
HYUNDAI = Path("opendbc_repo/opendbc/car/hyundai")


def _load(relative_path, names, *, owner=None, **namespace):
  path = REPO / relative_path
  tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
  body = tree.body
  if owner is not None:
    body = next(node.body for node in body if isinstance(node, ast.ClassDef) and node.name == owner)
  selected = [node for node in body
              if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name in names
              or isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id in names for t in node.targets)]
  exec(compile(ast.Module(body=selected, type_ignores=[]), str(path), "exec"), namespace)
  return NS(**namespace)


def _interpolate(query, x, y):
  for i in range(1, len(x)):
    if query < x[i]:
      fraction = max(0., (query - x[i - 1]) / (x[i] - x[i - 1]))
      return y[i - 1] + fraction * (y[i] - y[i - 1])
  return y[-1]


def _clip(value, lower, upper):
  return min(upper, max(lower, value))


np = NS(interp=_interpolate, max=max, clip=_clip)
state = NS(off="off", stopping="stopping", starting="starting", pid="pid")
mode = _load(CONTROL / "longitudinal_mode.py", ("read_longitudinal_mode",))
plan = _load(CONTROL / "drive_helpers.py", ("get_accel_from_plan",), np=np, DT_MDL=.05)
signal = _load(CONTROL / "longitudinal_planner.py", ("apply_signal_start_guard",), owner="LongitudinalPlanner")
pid = _load(Path("openpilot/common/pid.py"), ("PIDController",), np=np, Number=Number)
coasting = _load(CONTROL / "cruise_coasting.py", ("MAX_PLAN_AGE",))
parallax = _load(CONTROL / "carrot_cruise.py", ("decel_only", "brake_trim", "longitudinal_targets"),
                 DECEL_ONLY=runpy.run_path(str(REPO / "openpilot/selfdrive/car/parallax_auto.py"))["DECEL_ONLY"])
entry = runpy.run_path(str(REPO / "openpilot/selfdrive/carrot/lead_entry.py"))
long = _load(
  CONTROL / "longcontrol.py",
  ("LongControl", "long_control_state_trans", "HYUNDAI_LONGITUDINAL_KP", "HYUNDAI_LONGITUDINAL_KI",
   "HYUNDAI_LONGITUDINAL_KF", "STOPPING_ACCEL_DEFAULT", "STOPPING_ACCEL_MIN", "STOPPING_ACCEL_MAX"),
  np=np, math=math, DT_CTRL=.01, LongCtrlState=state, PIDController=pid.PIDController,
  Params=lambda: NS(get_float=lambda _: 50), CruiseCoastingControl=lambda: NS(reset=lambda: None),
  MAX_PLAN_AGE=coasting.MAX_PLAN_AGE, decel_only=parallax.decel_only, brake_trim=parallax.brake_trim,
  longitudinal_targets=parallax.longitudinal_targets, preview_vehicle=entry["preview_vehicle"], MAX_ENTRY_BRAKE=entry["MAX_ENTRY_BRAKE"],
)
stopping = runpy.run_path(str(REPO / HYUNDAI / "stopping.py"))
sender = _load(
  HYUNDAI / "hyundaicanfd.py",
  ("create_acc_control_scc2", "apply_canfd_stopping", "longitudinal_interlock_active", "apply_accel_jerk_limit",
   "ACC_CONTROL_DT"),
  copy=copy, math=math, clip_float=_clip, MOVING_SPEED=stopping["MOVING_SPEED"],
  STOP_LOWER_BAND=stopping["STOP_LOWER_BAND"],
  carlog=NS(warning=lambda _: None), _apply_scc_lead=lambda fields, *_: fields.update(HUD_LEAD_INFO=2),
  apply_signal_stop_object=lambda *_, **__: False,
)


class StockFollowTest(unittest.TestCase):
  def setUp(self):
    self.cp = NS(brand="hyundai", carFingerprint="KIA_PV5", openpilotLongitudinalControl=True,
                 notCar=False, passive=False, startingState=False, vEgoStarting=.1, startAccel=1.,
                 stopAccel=-.5, stoppingDecelRate=.8,
                 longitudinalTuning=NS(kpBP=[0.], kpV=[1.], kiBP=[0.], kiV=[0.], kf=1.))
    self.cs = NS(vEgo=0., aEgo=0., vEgoRaw=0., canValid=True, brakePressed=False, gasPressed=False,
                 gearShifter="drive", brakeHoldActive=False, parkingBrake=False,
                 wheelSpeeds=NS(fl=0., fr=0., rl=0., rr=0.),
                 cruiseState=NS(standstill=False, available=True), softHoldActive=0)
    self.long = long.LongControl(self.cp)
    self.stop = stopping["CanfdStopping"]()
    self.value = 0.

  def step(self, speeds, *, active=True, stop_guard=False):
    accel, should_stop, speed, _ = plan.get_accel_from_plan(
      speeds, [0.] * len(speeds), [0., .2, 1.2], action_t=.2, vEgoStopping=.5,
    )
    published = NS(output_a_target=accel, output_v_target_now=speed, output_should_stop=should_stop)
    signal.apply_signal_start_guard(published, NS(start_decision=NS(hold=stop_guard)), self.cs.vEgo)
    sample = NS(aTarget=published.output_a_target, vTargetNow=published.output_v_target_now,
                jTargetNow=0., shouldStop=published.output_should_stop)
    radar = NS(leadOne=NS(status=True, dRel=4.5))
    accel, _, _ = self.long.update(active, self.cs, sample, (-3.5, 2.), 0., radar)
    packer = NS(make_can_msg=lambda _, __, fields: fields)
    scc = NS(out=self.cs, scc_control={"COUNTER": 1}, softHoldActive=self.cs.softHoldActive,
             paddle_button_prev=0, canfdSccHoldActive=True)
    jerk = NS(carrot_cruise=0, jerk_u=2., jerk_l=2.)
    fields, self.value = sender.create_acc_control_scc2(
      packer, NS(ECAN=0), active, self.value, accel,
      self.long.long_control_state == state.stopping, False, 35,
      NS(leadDistanceBars=2), jerk, scc, self.stop,
    )
    return fields

  def test_standard_carrot_is_default_with_openpilot_longitudinal(self):
    definitions = json.loads((REPO / "openpilot/selfdrive/carrot_settings.json").read_text(encoding="utf-8"))
    setting = next(param for param in definitions["params"] if param["name"] == "LongitudinalControlMode")
    default = setting["default"]
    self.assertEqual(default, 1)
    self.assertEqual(mode.read_longitudinal_mode(self.cp, NS(get=lambda _: default)), 1)

  def test_held_stop_then_departing_plan_releases_stop_and_limits_jerk(self):
    held = self.step([0., 0., 0.])
    self.assertEqual(self.long.long_control_state, state.stopping)
    self.assertEqual((held["ACCMode"], held["StopReq"], held["aReqRaw"], held["aReqValue"]), (1, 1, 0., 0.))
    moving = self.step([0., .1, .8])
    self.assertEqual(self.long.long_control_state, state.pid)
    self.assertEqual((moving["ACCMode"], moving["StopReq"]), (1, 0))
    self.assertGreater(moving["aReqRaw"], 0.)
    self.assertAlmostEqual(moving["aReqValue"], .04)

  def test_independent_holds_keep_the_departing_plan_from_accelerating(self):
    for condition in ("signal", "soft_hold", "cruise_standstill", "brake", "avh", "parking", "gas", "gear", "disabled"):
      with self.subTest(condition=condition):
        self.setUp()
        self.step([0., 0., 0.])
        self.cs.cruiseState.standstill = condition == "cruise_standstill"
        self.cs.softHoldActive = int(condition == "soft_hold")
        self.cs.brakePressed = condition == "brake"
        self.cs.brakeHoldActive = condition == "avh"
        self.cs.parkingBrake = condition == "parking"
        self.cs.gasPressed = condition == "gas"
        self.cs.gearShifter = "park" if condition == "gear" else "drive"
        blocked = self.step([0., .1, .8], active=condition != "disabled", stop_guard=condition == "signal")
        self.assertLessEqual(blocked["aReqRaw"], 0.)
        self.assertLessEqual(blocked["aReqValue"], 0.)
        if condition in ("signal", "soft_hold", "cruise_standstill"):
          self.assertEqual(blocked["StopReq"], 1)
        if condition == "disabled":
          self.assertEqual((blocked["ACCMode"], self.long.long_control_state), (0, state.off))


if __name__ == "__main__":
  unittest.main()
