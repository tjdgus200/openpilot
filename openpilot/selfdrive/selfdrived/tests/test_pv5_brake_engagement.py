"""Exercise the PV5 brake entry policy using production event and state logic."""

import ast
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from openpilot.cereal import car, log
from openpilot.selfdrive.selfdrived.tests.test_model_startup_events import Events, state_machine

EventName = log.OnroadEvent.EventName
SafetyModel = car.CarParams.SafetyModel
State = log.SelfdriveState.OpenpilotState
SOURCE = Path(__file__).resolve().parents[1] / 'selfdrived.py'


@pytest.fixture(scope='module')
def policy():
  module = ast.parse(SOURCE.read_text(encoding='utf8'))
  cls = next(node for node in module.body if isinstance(node, ast.ClassDef) and node.name == 'SelfdriveD')
  methods = ('_pandas_ready_for_brake_entry', '_update_pv5_brake_engagement')
  helpers = [node for node in cls.body if isinstance(node, ast.FunctionDef) and node.name in methods]
  namespace = dict(car=car, log=log, EventName=EventName, SafetyModel=SafetyModel,
                   DT_CTRL=.01, IGNORED_SAFETY_MODES=(SafetyModel.silent, SafetyModel.noOutput),
                   ET=NS(ENABLE='ENABLE', NO_ENTRY='NO_ENTRY'))
  exec(compile(ast.Module(body=helpers, type_ignores=[]), str(SOURCE), 'exec'), namespace)
  update_events = next(node for node in cls.body if isinstance(node, ast.FunctionDef) and node.name == 'update_events')
  valid_can = next(node for node in update_events.body if isinstance(node, ast.If) and ast.unparse(node.test) == 'CS.canValid')
  can_code = compile(ast.Module(body=[valid_can], type_ignores=[]), str(SOURCE), 'exec')
  step = next(node for node in cls.body if isinstance(node, ast.FunctionDef) and node.name == 'step')
  transition = next(node for node in step.body if isinstance(node, ast.If) and
                    any(isinstance(child, ast.Call) and ast.unparse(child.func) == 'self.state_machine.update'
                        for child in ast.walk(node)))
  transition_code = compile(ast.Module(body=[transition], type_ignores=[]), str(SOURCE), 'exec')

  def update(ctx, cs):
    ctx._pandas_ready_for_brake_entry = lambda: namespace[methods[0]](ctx)
    ctx._update_pv5_brake_engagement = lambda current: namespace[methods[1]](ctx, current)
    exec(can_code, dict(namespace, self=ctx, CS=cs))

  panda_checks = next(node for node in update_events.body if isinstance(node, ast.For) and
                      ast.unparse(node.iter) == "enumerate(self.sm['pandaStates'])")
  panda_code = compile(ast.Module(body=[panda_checks], type_ignores=[]), str(SOURCE), 'exec')

  def advance(ctx, cs):
    exec(transition_code, dict(namespace, self=ctx, CS=cs))

  def mismatch(ctx):
    exec(panda_code, dict(namespace, self=ctx))

  return NS(update=update, advance=advance, mismatch=mismatch)


class OnroadEvents(list):
  types = Events.types

  @property
  def events(self):
    return self

  def contains(self, kind):
    return any(kind in self.types[event] for event in self)

  def add(self, event):
    self.append(event)

  def add_from_msg(self, events):
    self.extend(events)


class PandaMessages(dict):
  frame = 0

  def __init__(self, states, healthy):
    super().__init__(pandaStates=states, carControl=car.CarControl.new_message())
    self.healthy = healthy

  def all_checks(self, services):
    assert services == ['pandaStates']
    return self.healthy


def panda(**overrides):
  return NS(**dict(dict(safetyModel=SafetyModel.hyundaiCanfd, safetyParam=42, alternativeExperience=0,
                        controlsAllowed=True, safetyRxChecksInvalid=False, faults=[]), **overrides))


def car_params(fingerprint='KIA_PV5', **overrides):
  return NS(**dict(dict(brand='hyundai', carFingerprint=fingerprint, notCar=False, pcmCruise=True, passive=False,
                        alternativeExperience=0, safetyConfigs=[NS(safetyModel=SafetyModel.hyundaiCanfd,
                                                                   safetyParam=42)]), **overrides))


def scenario(pandas, healthy=True, cp=None):
  return NS(CP=cp or car_params(), sm=PandaMessages(pandas, healthy), enabled=False, active=False, initialized=True, events=OnroadEvents(),
            pv5_brake_entry_rejected=False, CS_prev=car.CarState.new_message(),
            params=NS(get_bool=lambda _: True))


def tick(policy, ctx, sm, *, pedal=True, stopped=True, request=None, can_valid=True, gas=False, regen=False, later_events=()):
  cs = car.CarState.new_message(brakePressed=pedal, standstill=stopped, canValid=can_valid,
                                gasPressed=gas, regenBraking=regen)
  ctx.events = OnroadEvents()
  input_events = [] if request is None else [request]
  if pedal and stopped:
    input_events.append(EventName.preEnableStandstill)
  ctx.car_events = NS(update=lambda *_: NS(to_msg=lambda: input_events))
  policy.update(ctx, cs)
  ctx.events.extend(later_events)
  ctx.state_machine = sm
  policy.advance(ctx, cs)
  ctx.CS_prev = cs
  return ctx.enabled, ctx.active


@pytest.mark.parametrize('extra', [None, SafetyModel.silent, SafetyModel.noOutput])
@pytest.mark.parametrize('enable_event', [EventName.pcmEnable, EventName.buttonEnable])
def test_authorized_standstill_waits_until_release(policy, extra, enable_event):
  ctx = scenario([panda()] + ([] if extra is None else [panda(safetyModel=extra, controlsAllowed=False)]))
  sm = state_machine()
  assert tick(policy, ctx, sm) == (False, False)
  assert tick(policy, ctx, sm, request=enable_event) == (True, False)
  assert sm.state == State.preEnabled
  assert tick(policy, ctx, sm) == (True, False)
  assert tick(policy, ctx, sm, pedal=False) == (True, True)


@pytest.mark.parametrize('pandas,healthy', [
  ([], True),
  ([panda()], False),
  ([panda(controlsAllowed=False)], True),
  ([panda(safetyRxChecksInvalid=True)], True),
  ([panda(safetyModel=SafetyModel.silent)], True),
  ([panda(safetyModel=SafetyModel.noOutput)], True),
  ([panda(safetyModel=SafetyModel.hyundai)], True),
  ([panda(safetyParam=43)], True),
  ([panda(alternativeExperience=1)], True),
  ([panda(), panda()], True),
])
def test_unready_panda_blocks_held_brake_entry(policy, pandas, healthy):
  ctx = scenario(pandas, healthy)
  sm = state_machine()
  assert tick(policy, ctx, sm) == (False, False)
  assert tick(policy, ctx, sm, request=EventName.buttonEnable) == (False, False)
  assert EventName.pedalPressed in ctx.events


def test_denied_request_never_activates_after_two_seconds_or_on_release(policy):
  ctx = scenario([panda(controlsAllowed=False)])
  sm = state_machine()
  assert tick(policy, ctx, sm) == (False, False)
  assert tick(policy, ctx, sm, request=EventName.buttonEnable) == (False, False)
  for _ in range(250):
    assert tick(policy, ctx, sm) == (False, False)
    assert sm.state == State.disabled
  ctx.sm['pandaStates'] = [panda()]
  assert tick(policy, ctx, sm, pedal=False, request=EventName.pcmEnable) == (False, False)
  assert EventName.pedalPressed in ctx.events
  assert tick(policy, ctx, sm, pedal=False) == (False, False)
  assert tick(policy, ctx, sm, pedal=False, request=EventName.pcmEnable) == (True, True)


def test_unrelated_release_preserves_normal_request(policy):
  ctx = scenario([panda(controlsAllowed=False)])
  sm = state_machine()
  assert tick(policy, ctx, sm) == (False, False)
  assert tick(policy, ctx, sm, pedal=False, request=EventName.pcmEnable) == (True, True)


@pytest.mark.parametrize('cp', [car_params('KIA_EV6'), car_params(brand='ford'), car_params(notCar=True)])
def test_other_platforms_retain_existing_held_brake_entry(policy, cp):
  ctx = scenario([], False, cp)
  sm = state_machine()
  assert tick(policy, ctx, sm) == (False, False)
  assert tick(policy, ctx, sm, request=EventName.buttonEnable) == (True, False)
  assert EventName.pedalPressed not in ctx.events


def test_existing_enabled_state_is_independent_of_entry_policy(policy):
  ctx = scenario([], False)
  sm = state_machine()
  assert tick(policy, ctx, sm, pedal=False, request=EventName.buttonEnable) == (True, True)
  assert tick(policy, ctx, sm, request=EventName.pcmEnable) == (False, False)
  assert EventName.pedalPressed in ctx.events


@pytest.mark.parametrize('second_present', [False, True])
def test_every_expected_controller_must_be_present(policy, second_present):
  cp = car_params()
  cp.safetyConfigs.append(NS(safetyModel=SafetyModel.hyundaiCanfd, safetyParam=43))
  ctx = scenario([panda()] + ([panda(safetyParam=43)] if second_present else []), cp=cp)
  sm = state_machine()
  assert tick(policy, ctx, sm) == (False, False)
  assert tick(policy, ctx, sm, request=EventName.buttonEnable) == (second_present, False)


@pytest.mark.parametrize('inputs', [{'gas': True}, {'regen': True}, {'stopped': False}])
def test_existing_accelerator_regen_and_moving_brake_still_block_entry(policy, inputs):
  ctx = scenario([panda()])
  sm = state_machine()
  assert tick(policy, ctx, sm) == (False, False)
  assert tick(policy, ctx, sm, request=EventName.buttonEnable, **inputs) == (False, False)
  assert EventName.pedalPressed in ctx.events


def test_invalid_can_does_not_clear_rejected_release(policy):
  ctx = scenario([panda(controlsAllowed=False)])
  sm = state_machine()
  assert tick(policy, ctx, sm) == (False, False)
  assert tick(policy, ctx, sm, request=EventName.buttonEnable) == (False, False)
  assert tick(policy, ctx, sm, pedal=False, can_valid=False,
              later_events=[EventName.pcmEnable]) == (False, False)
  assert EventName.pedalPressed in ctx.events
  assert ctx.pv5_brake_entry_rejected
  ctx.sm['pandaStates'] = [panda()]
  assert tick(policy, ctx, sm, pedal=False, request=EventName.pcmEnable) == (False, False)


@pytest.mark.parametrize('counter,panda_fault,disables', [
  (199, {}, False),
  (200, {}, True),
  (0, {'safetyRxChecksInvalid': True}, True),
  (0, {'safetyParam': 43}, True),
])
def test_genuine_controls_mismatch_still_disables_pre_enabled(policy, counter, panda_fault, disables):
  ctx = scenario([panda()])
  sm = state_machine()
  assert tick(policy, ctx, sm) == (False, False)
  assert tick(policy, ctx, sm, request=EventName.buttonEnable) == (True, False)
  ctx.events = OnroadEvents([EventName.preEnableStandstill])
  ctx.sm.frame = 2000
  ctx.sm['pandaStates'] = [panda(**panda_fault)]
  ctx.mismatch_counter = counter
  policy.mismatch(ctx)
  assert (EventName.controlsMismatch in ctx.events) is disables
  assert sm.update(ctx.events) == (not disables, False)


def test_existing_no_entry_keeps_genuine_mismatch_as_the_denial(policy):
  ctx = scenario([panda(controlsAllowed=False)])
  sm = state_machine()
  assert tick(policy, ctx, sm) == (False, False)
  assert tick(policy, ctx, sm, request=EventName.buttonEnable,
              later_events=[EventName.controlsMismatch]) == (False, False)
  assert EventName.controlsMismatch in ctx.events
  assert EventName.pedalPressed not in ctx.events


def test_same_sample_brake_press_has_only_original_pedal_event(policy):
  ctx = scenario([panda(controlsAllowed=False)])
  sm = state_machine()
  assert tick(policy, ctx, sm, request=EventName.buttonEnable) == (False, False)
  assert ctx.events.count(EventName.pedalPressed) == 1
