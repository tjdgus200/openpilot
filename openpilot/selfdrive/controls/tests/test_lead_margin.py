import ast
from pathlib import Path
from types import SimpleNamespace as Obj
import pytest

from openpilot.selfdrive.controls.lib.lead_margin import LeadMargin


class Inputs(dict):
  def __init__(self):
    super().__init__(
      carState=Obj(vEgo=9., canValid=True, gearShifter='drive', standstill=False,
                   leftBlinker=False, rightBlinker=False, gasPressed=False, brakePressed=False,
                   canTimeout=False, regenBraking=False, parkingBrake=False, brakeHoldActive=False,
                   softHoldActive=False, cruiseCancelState=False, stockAeb=False, stockFcw=False,
                   activateCruise=0, carrotCruise=0, parallaxAutoState=0),
      carControl=Obj(longActive=True, actuators=Obj(parallaxActive=False)), controlsState=Obj(),
      selfdriveState=Obj(enabled=True),
      radarState=Obj(leadOne=Obj(status=True, radar=True, radarTrackId=44, dRel=8., vRel=-1., yRel=.2),
                     radarErrors=Obj(canError=False, radarFault=False, wrongConfig=False, radarUnavailableTemporary=False)),
    )
    self.valid = dict.fromkeys(self, True)
    self.alive = dict.fromkeys(self, True)
    self.logMonoTime = {}
    self.margin = LeadMargin()
    self.now = 0.

  def run(self, dt=.05, target=-.3, minimum=-2., enabled=True, stale=None, desired=14.):
    self.now += dt
    self.logMonoTime = {s: int((self.now - (.2 if s == stale else .015))*1e9) for s in self}
    return self.margin.apply(self, self.now, target, desired, enabled, minimum)


@pytest.fixture
def active():
  u = Inputs()
  a = [u.run() for _ in range(41)]
  assert min(a[:10]) == -.3 and a[-1] == -.75
  assert max(abs(b-c) for b, c in zip(a, a[1:])) <= .35*.05+1e-8
  return u


@pytest.mark.parametrize('attr,value', [
  ('brakePressed', True), ('gasPressed', True), ('canValid', False), ('leftBlinker', True),
  ('rightBlinker', True), ('standstill', True), ('gearShifter', 'park'), ('vEgo', 3.), ('vEgo', 23.),
  ('canTimeout', True), ('regenBraking', True), ('parkingBrake', True), ('brakeHoldActive', True),
  ('softHoldActive', True), ('cruiseCancelState', True), ('stockAeb', True), ('stockFcw', True),
  ('activateCruise', -1), ('carrotCruise', 1), ('parallaxAutoState', 4),
])
def test_driver_and_vehicle(active, attr, value):
  setattr(active['carState'], attr, value)
  assert active.run() == -.3


@pytest.mark.parametrize('attr,value', [
  ('radarTrackId', 45), ('radarTrackId', -1), ('status', False), ('radar', False),
  ('yRel', 1.3), ('vRel', float('nan')), ('dRel', float('inf')),
])
def test_tracking(active, attr, value):
  setattr(active['radarState'].leadOne, attr, value)
  assert active.run() == -.3


@pytest.mark.parametrize('service', list(Inputs()))
@pytest.mark.parametrize('block', ['stale', 'invalid', 'dead'])
def test_message_health(active, service, block):
  if block == 'invalid':
    active.valid[service] = False
  elif block == 'dead':
    active.alive[service] = False
  assert active.run(stale=service if block == 'stale' else None) == -.3
  assert active.margin.track is None


def test_unmodified_targets(active):
  assert active.run(minimum=-.35) == -.35
  assert active.run(target=-1.7) >= -1.8
  assert active.run(target=-3.1) == -3.1
  assert active.run(target=.25) == .25
  assert active.run(dt=.25) == -.3
  assert active.run(enabled=False) == -.3
  assert active.run(desired=float('nan')) == -.3


@pytest.mark.parametrize('flag', ['disabled', 'parallax', 'inactive'])
def test_active_state(active, flag):
  if flag == 'disabled':
    active['selfdriveState'].enabled = False
  elif flag == 'parallax':
    active['carControl'].actuators.parallaxActive = True
  else:
    active['carControl'].longActive = False
  assert active.run() == -.3


def test_no_deficit_or_opening():
  u = Inputs()
  lead = u['radarState'].leadOne
  lead.dRel = 15.
  assert all(u.run() == -.3 for _ in range(40))
  lead.dRel, lead.vRel = 8., 1.
  assert all(u.run() == -.3 for _ in range(40))


def test_margin_and_queue_speed_ranges_do_not_overlap():
  from openpilot.selfdrive.controls.lib.queue_follow import QueueFollow

  for speed in (0., 1., 2.29, 2.3, 3., 4., 4.01, 10., 21.99, 22.):
    car = Obj(vEgo=speed, standstill=False, aEgo=0., gasPressed=False, brakePressed=False, softHoldActive=False,
              brakeHoldActive=False, parkingBrake=False, canValid=True)
    lead = Obj(status=True, radar=True, radarTrackId=12, aLeadK=0., vRel=-.4, vLead=1., dRel=8., yRel=0.)
    queue = QueueFollow()
    margin = LeadMargin()
    for i in range(80):
      t = 1. + i * .05
      relief = queue.update(car, lead, t, 6., enabled=True, stopping=False)
      target = margin.step(t, -.5, True, lead, speed, 12.)
      assert not (relief and target < -.5)
    assert (target < -.5) == (4. < speed < 22.)
    if speed == 1.:
      assert relief > 0.


@pytest.mark.parametrize('attr,value', [
  ('vEgo', 4.), ('vEgo', 22.),
])
def test_strict_speed_limits(active, attr, value):
  setattr(active['carState'], attr, value)
  assert active.run() == -.3


def test_reacquire_after_cutin(active):
  active['radarState'].leadOne.radarTrackId += 1
  assert all(active.run() == -.3 for _ in range(10))
  assert active.run() <= -.3
  assert -.35 < active.run() < -.3


def test_short_gap_alone_is_not_enough():
  u = Inputs()
  lead = u['radarState'].leadOne
  lead.vRel = -.2
  assert all(u.run() == -.3 for _ in range(30))
  lead.vRel = -1.
  lead.dRel = 13.75
  assert all(u.run() == -.3 for _ in range(30))


@pytest.mark.parametrize('fault', ['canError', 'radarFault', 'wrongConfig', 'radarUnavailableTemporary'])
def test_radar_fault_clears_trim(active, fault):
  errors = active['radarState'].radarErrors
  setattr(errors, fault, True)
  assert active.run() == -.3
  assert active.margin.track is None


def test_cancel_requires_new_dwell(active):
  active['carState'].cruiseCancelState = True
  assert active.run() == -.3
  active['carState'].cruiseCancelState = False
  assert all(active.run() == -.3 for _ in range(10))
  assert active.run() <= -.3
  assert -.35 < active.run() < -.3


@pytest.fixture
def planner_margin_block():
  # Run the exact post-arbitration planner block with a synthetic MPC outcome.
  path = Path(__file__).resolve().parents[1] / 'lib' / 'longitudinal_planner.py'
  planner = next(node for node in ast.parse(path.read_text(encoding='utf-8')).body
                 if isinstance(node, ast.ClassDef) and node.name == 'LongitudinalPlanner')
  update = next(node for node in planner.body if isinstance(node, ast.FunctionDef) and node.name == 'update')
  block = next(node for node in update.body if isinstance(node, ast.If)
               and ast.unparse(node.test) == 'self._pv5_lead_margin is not None')
  return compile(ast.Module(body=[block], type_ignores=[]), str(path), 'exec')


@pytest.mark.parametrize('block', [None, 'otherCar', 'mode4', 'mode5', 'experimental', 'queue', 'noPreview',
                                  'lead1', 'modelSource', 'solveFailed', 'fcw', 'stop', 'reset', 'force', 'laneChange'])
def test_planner_admission(active, planner_margin_block, block):
  planner = Obj(_pv5_lead_margin=active.margin, control_mode=1, fcw=False, output_should_stop=False,
                reset_decel_timer=0, mpc=Obj(source='lead0', last_solve_ok=True, desired_distance=14.))
  carrot = Obj(lane_change_active=False)
  state = {'self': planner, 'carrot': carrot, 'sm': active, 'experimental': False, 'rolling_relief': 0.,
           'preview_enabled': True, 'force_slow_decel': False, 'accel_limits_turns': [-2., 1.], 'output_a_target': -.3}
  changes = {
    'otherCar': (vars(planner), '_pv5_lead_margin', None),
    'mode4': (vars(planner), 'control_mode', 4),
    'mode5': (vars(planner), 'control_mode', 5),
    'experimental': (state, 'experimental', True),
    'queue': (state, 'rolling_relief', .3),
    'noPreview': (state, 'preview_enabled', False),
    'lead1': (vars(planner.mpc), 'source', 'lead1'),
    'modelSource': (vars(planner.mpc), 'source', 'e2e'),
    'solveFailed': (vars(planner.mpc), 'last_solve_ok', False),
    'fcw': (vars(planner), 'fcw', True),
    'stop': (vars(planner), 'output_should_stop', True),
    'reset': (vars(planner), 'reset_decel_timer', 1),
    'force': (state, 'force_slow_decel', True),
    'laneChange': (vars(carrot), 'lane_change_active', True),
  }
  if block is not None:
    fields, name, value = changes[block]
    fields[name] = value
  # Advance the production helper's clock and feed it a fresh synchronized input.
  active.now += .05
  active.logMonoTime = dict.fromkeys(active, int((active.now - .015) * 1e9))
  state['time'] = Obj(monotonic=lambda: active.now)
  exec(planner_margin_block, state)
  assert state['output_a_target'] == (-.75 if block is None else -.3)
  if block not in (None, 'otherCar'):
    assert active.margin.track is None


@pytest.mark.parametrize('field, value', [('brand', 'mock'), ('carFingerprint', 'KIA_EV6'), ('notCar', True),
                                          ('passive', True), ('openpilotLongitudinalControl', False)])
def test_margin_state_only_allocated_for_actual_pv5_long(field, value):
  from openpilot.selfdrive.carrot.lead_entry import preview_vehicle

  path = Path(__file__).resolve().parents[1] / 'lib' / 'longitudinal_planner.py'
  planner = next(node for node in ast.parse(path.read_text(encoding='utf-8')).body
                 if isinstance(node, ast.ClassDef) and node.name == 'LongitudinalPlanner')
  init = next(node for node in planner.body if isinstance(node, ast.FunctionDef) and node.name == '__init__')
  allocation = [node for node in init.body if isinstance(node, ast.Assign)
                and ast.unparse(node.targets[0]) in ('pv5_long', 'self._pv5_lead_margin')]
  code = compile(ast.Module(body=allocation, type_ignores=[]), str(path), 'exec')
  cp = Obj(brand='hyundai', carFingerprint='KIA_PV5', notCar=False, passive=False, openpilotLongitudinalControl=True)
  planner = Obj()
  state = {'CP': cp, 'self': planner, 'preview_vehicle': preview_vehicle, 'LeadMargin': LeadMargin}
  exec(code, state)
  assert isinstance(planner._pv5_lead_margin, LeadMargin)
  setattr(cp, field, value)
  exec(code, state)
  assert planner._pv5_lead_margin is None
