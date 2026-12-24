"""Run the longitudinal slice of Controls.state_control with synthetic sensor data."""
import ast
from types import SimpleNamespace as NS
import unittest

from openpilot.selfdrive.controls.lib.tests import test_native_plus as native
from openpilot.selfdrive.controls.tests import test_pv5_stock_follow as stock


def _longitudinal_block():
  # Exercise the actual selector, LongControl and final actuator assignment without hardware IPC.
  path = stock.REPO / stock.CONTROL.parent / "controlsd.py"
  tree = ast.parse(path.read_text(encoding="utf-8"))
  controls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Controls")
  body = next(n.body for n in controls.body if isinstance(n, ast.FunctionDef) and n.name == "state_control")
  assignments = {ast.unparse(n.targets[0]): i for i, n in enumerate(body) if isinstance(n, ast.Assign)}
  block = body[assignments["selector"]:assignments["actuators.jerk"] + 1]
  return compile(ast.Module(body=block, type_ignores=[]), str(path), "exec")


class TestPv5ModelBrake(unittest.TestCase):
  block = _longitudinal_block()

  def setUp(self):
    moving = native.NativePlusTargets()
    moving.setUp()
    f = self.f = moving.f
    f.cs.vEgoRaw = f.cs.vEgo
    f.plan.vTargetNow = f.cs.vEgo
    f.plan.modelPlusFarLimit = -.35
    f.sm["driverMonitoringState"].dm2Disabled = True
    self.controls = NS(sm=f.sm, CP=f.cp, model_long=f.selector, LoC=f.long, is_real_pv5=True, pv5_accel_guard=None)
    self.step(0.)

  def step(self, request, *, active=True, lower=-4., forced=False, reuse_plan=False):
    f = self.f
    f.now += 50_000_000
    f.sm.logMonoTime = dict.fromkeys(f.sm, f.now)
    f.model.frameId += 1
    f.model.timestampEof = f.radar.mdMonoTime = f.now - 45_000_000
    f.action.desiredAcceleration = request
    if reuse_plan:
      f.sm.logMonoTime["longitudinalPlan"] -= 50_000_000
    else:
      f.plan.liveTracksMonoTime = f.plan.modelMonoTime = f.plan.deprecated.radarStateMonoTime = f.now
    actuators = NS()
    env = dict(parallax=None, entry=None, radar_fresh=False, decel_only=stock.parallax.decel_only,
               self=self.controls, CS=f.cs, CC=NS(longActive=active), long_plan=f.plan,
               actuators=actuators, pid_accel_limits=(lower, 2.5), t_since_plan=0.,
               selfdrive=NS(state=forced), State=NS(softDisabling=True), time=NS(monotonic_ns=lambda: f.now),
               CANFD_STOP_ENTRY_SPEED=stock.stopping["ENTRY_SPEED"], LongCtrlState=stock.state)
    exec(self.block, env)
    return actuators

  def test_same_tick_and_release_while_stopping(self):
    f = self.f
    f.action.shouldStop = True
    first = self.step(-2.)
    self.assertEqual((first.longControlState, first.aTarget, first.accel), (stock.state.stopping, -2., -2.))
    self.assertEqual(self.step(-3., reuse_plan=True).accel, -3.)
    # A temporary model request must not become the one-way stopping ramp's stored floor.
    released = self.step(-.1)
    self.assertGreater(released.accel, -.5)
    self.assertLessEqual(released.accel, -.35)

  def test_can_request_keeps_jerk_and_hold(self):
    f = self.f
    f.action.shouldStop = True
    packer = NS(make_can_msg=lambda _, __, fields: fields)
    scc = NS(out=f.cs, scc_control={"COUNTER": 1}, softHoldActive=0, paddle_button_prev=0, canfdSccHoldActive=True)
    jerk = NS(carrot_cruise=0, jerk_u=2., jerk_l=2.)

    def packet(previous):
      a = self.step(-2.)
      return stock.sender.create_acc_control_scc2(
        packer, NS(ECAN=0), True, previous, a.accel, a.longControlState == stock.state.stopping,
        False, 35, NS(leadDistanceBars=2), jerk, scc, f.stop,
      )[0]

    approach = packet(0.)
    self.assertEqual((approach["StopReq"], approach["aReqRaw"]), (0, -2.))
    self.assertAlmostEqual(approach["aReqValue"], -.04)
    f.cs.vEgo = f.cs.vEgoRaw = 0.
    f.cs.standstill = True
    held = packet(approach["aReqValue"])
    self.assertEqual((held["StopReq"], held["aReqRaw"], held["aReqValue"]), (1, 0., 0.))

  def test_plan_stop_and_vehicle_bound(self):
    self.f.plan.shouldStop = True
    self.f.plan.aTarget = -.5
    self.assertEqual(self.step(-5., lower=-2.5).accel, -2.5)
    self.f.plan.aTarget = -2.8
    self.assertEqual(self.step(-.2).accel, -2.8)

  def test_moving_pid_and_stricter_assist(self):
    self.assertEqual(self.step(-1.7).accel, -1.7)
    self.assertEqual(self.step(.6).accel, -.35)
    self.f.plan.modelPlusFarLimit = .2
    self.assertEqual(self.step(-1.7).accel, -1.7)
    self.assertEqual(self.step(.6).accel, .2)

  def test_other_car_and_native_mode_keep_original_stop_ramp(self):
    for other in (False, True):
      with self.subTest(other_car=other):
        self.setUp()
        f = self.f
        if other:
          self.controls.is_real_pv5 = False
        else:
          f.selector.plus = None
          f.plan.longitudinalControlMode = 3
        f.action.shouldStop = True
        self.assertGreater(self.step(-2.).accel, -1.)

  def test_stop_entry_and_standstill_keep_original_ramp(self):
    for v, standstill, cruise in ((.7, False, False), (.0, True, True), (2., True, False), (2., False, True)):
      with self.subTest(v=v, standstill=standstill, cruise=cruise):
        self.setUp()
        f = self.f
        f.cs.vEgo, f.cs.standstill, f.cs.cruiseState.standstill = v, standstill, cruise
        f.action.shouldStop = True
        self.assertGreater(self.step(-2.).accel, -1.)

  def test_no_override_when_unselected(self):
    for field in ("gasPressed", "brakePressed", "inactive", "invalid_model", "forced"):
      with self.subTest(field=field):
        self.setUp()
        f = self.f
        f.action.shouldStop = True
        if field in ("gasPressed", "brakePressed"):
          setattr(f.cs, field, True)
        if field == "invalid_model":
          f.sm.valid["modelV2"] = False
        a = self.step(-2., active=field != "inactive", forced=field == "forced")
        self.assertFalse(self.controls.model_selected)
        if field == "inactive":
          self.assertEqual(a.accel, 0.)
        elif field != "forced":  # the existing forced-deceleration fallback can itself brake
          self.assertGreater(a.accel, -2.)
