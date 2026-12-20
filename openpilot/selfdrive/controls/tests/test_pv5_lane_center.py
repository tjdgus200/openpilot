from types import SimpleNamespace

import pytest

from openpilot.cereal import log
from openpilot.selfdrive.controls.tests.test_lateral_startup_control import control_fixture


def setup_control(offset, selected=1):
  clock = SimpleNamespace(now=100.0)
  control, step = control_fixture(monotonic=lambda: clock.now)
  control.is_real_pv5 = True
  settings = {'Pv5LaneBoundaryAssist': selected}
  get_bool = control.params.get_bool
  control.params.get_bool = lambda key: settings[key] == 1 if key in settings else get_bool(key)
  sm = control.sm
  cs = sm['carState']
  cs.canValid = True
  cs.gearShifter = 'park'
  cs.standstill = True
  cs.vEgo = 0.
  cs.steeringAngleDeg = 0.
  sm['radarState'] = log.RadarState.new_message()
  sm['driverMonitoringState'] = log.DriverMonitoringState.new_message()
  model = sm['modelV2']
  xs = [0., 5., 10., 15., 20., 40., 60.]
  model.position.x = xs
  model.position.y = [0.] * len(xs)
  model.init('laneLines', 4)
  model.laneLineProbs = [0., .99, .99, 0.]
  model.laneLineStds = [0., .1, .1, 0.]
  for i, y in ((1, offset - 1.7), (2, offset + 1.7)):
    model.laneLines[i].x = xs
    model.laneLines[i].y = [y] * len(xs)
  model.init('leadsV3', 3)
  sm.seen.update(radarState=True, driverMonitoringState=True)
  sm.valid.update(radarState=True, driverMonitoringState=True)
  sm.alive.update(radarState=True, driverMonitoringState=True)
  def tick(*, new_model=True, repeated=False, stale=None):
    clock.now += .01
    sm.frame += 1
    if new_model:
      model.frameId += 1
    if new_model or repeated:
      sm.recv_frame['modelV2'] = sm.frame
    last_model_time = getattr(sm, 'recv_time', {}).get('modelV2', clock.now)
    sm.recv_time = dict.fromkeys(sm, clock.now)
    if not (new_model or repeated):
      sm.recv_time['modelV2'] = last_model_time
    if stale:
      sm.recv_time[stale] -= .3
    return step()[0]

  return control, settings, tick


def drive(control, cruise_active=True):
  control.sm['carState'].gearShifter = 'drive'
  control.sm['carState'].standstill = False
  control.sm['carState'].vEgo = 20.
  control.sm['selfdriveState'].enabled = control.sm['selfdriveState'].active = cruise_active


@pytest.mark.parametrize('cruise', [False, True])
@pytest.mark.parametrize('offset', [-.65, 0., .65])
@pytest.mark.parametrize('curvature', [-.002, 0., .002])
def test_stale_boundary_switch_cannot_steer_or_change_model(offset, cruise, curvature):
  control, settings, tick = setup_control(offset, 1)
  other, _, other_tick = setup_control(0., 0)
  for item in (control, other):
    drive(item, cruise)
    item.sm['modelV2'].action.desiredCurvature = curvature
  for i in range(140):
    if i in (55, 95):
      settings['Pv5LaneBoundaryAssist'] ^= 1
    cc = tick()
    assert cc.latActive
    assert cc.to_dict() == other_tick().to_dict()
    assert control.sm['modelV2'].action.desiredCurvature == pytest.approx(curvature)
    if not curvature:
      assert cc.actuators.curvature == 0.
  if curvature:
    assert cc.actuators.curvature * curvature > 0.


@pytest.mark.parametrize('speed', [.31, .5, 1., 2., 4.9, 5.01])
@pytest.mark.parametrize('cruise', [False, True])
def test_existing_lateral_admission_has_no_edge_steering(speed, cruise):
  control, _, tick = setup_control(.65)
  drive(control, cruise)
  control.sm['carState'].vEgo = speed
  for _ in range(120):
    cc = tick()
  assert cc.latActive
  assert cc.actuators.curvature == 0.


@pytest.mark.parametrize('speed', [0., .1, .29, .3])
def test_no_change_to_existing_vehicle_lateral_speed_admission(speed):
  control, _, tick = setup_control(.65)
  baseline, _, baseline_tick = setup_control(0., 0)
  drive(control)
  drive(baseline)
  control.sm['carState'].vEgo = speed
  baseline.sm['carState'].vEgo = speed
  # carState stores Float32:0.3 rounds above Python's0.3. Compare the actual
  # existing admission, rather than imposing a new rounded threshold in a test.
  cc, previous = tick(), baseline_tick()
  assert cc.latActive == previous.latActive
  assert cc.actuators.curvature == previous.actuators.curvature


@pytest.mark.parametrize('fault', ['can', 'temporary', 'permanent', 'inactive'])
def test_existing_vehicle_lateral_admission_still_disables_actuation(fault):
  control, _, tick = setup_control(.1)
  drive(control)
  control.sm['modelV2'].action.desiredCurvature = .003
  cs = control.sm['carState']
  if fault == 'can':
    cs.canValid = False
  elif fault == 'temporary':
    cs.steerFaultTemporary = True
  elif fault == 'permanent':
    cs.steerFaultPermanent = True
  else:
    cs.latEnabled = False
  assert not tick().latActive
