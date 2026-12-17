"""PV5 radar DEC policy and adapter regressions."""
from types import SimpleNamespace as NS

import pytest

from openpilot.selfdrive.controls.lib.pv5_radar_dec import Pv5ModelRadarAssist, Pv5RadarDec, RadarDecision, create_longitudinal_assist


def controller(tracks=3, enabled=True, master=True, model=False, **changes):
  cp = dict(carFingerprint='KIA_PV5', brand='hyundai', notCar=False, passive=False,
            openpilotLongitudinalControl=True, radarUnavailable=False)
  flags = {'Pv5RadarDec': enabled, 'Pv5LongitudinalAssist': master, 'Pv5ModelRadarAssist': model}
  params = NS(get_bool=flags.__getitem__,
              get_int=lambda k: tracks if k == 'EnableRadarTracks' else 0)
  return create_longitudinal_assist(NS(**(cp | changes)), params)


@pytest.mark.parametrize("change", [dict(notCar=True), dict(brand='mock'), dict(carFingerprint='other'), dict(passive=True),
                                    dict(openpilotLongitudinalControl=False), dict(radarUnavailable=True), dict(enabled=False),
                                    dict(tracks=0), dict(tracks=-2), dict(tracks=-1), dict(tracks=4)])
def test_scope(change):
  assert controller(**change) is None
  if 'enabled' not in change:
    assert controller(model=True, **change) is None


@pytest.mark.parametrize('tracks', [1, 2, 3])
def test_front_modes(tracks):
  assert isinstance(controller(tracks), Pv5RadarDec)


def test_moving_lead_precedes_short_trajectory_until_collision_evidence():
  d = RadarDecision()
  assert not any(d.step(26., 93., False, True, 5., 0) for _ in range(50))
  # Filter observes the previous estimate before feeding the latest crash count.
  assert not d.step(26., 93., False, True, 5., 1)
  assert not d.step(26., 93., False, True, 5., 2)
  assert d.step(26., 93., False, True, 5., 3)
  assert all(d.step(26., 93., False, True, 105., 0) for _ in range(10))
  assert not [d.step(26., 93., False, True, 105., 0) for _ in range(60)][-1]


def test_stopped_lead_and_moving_without_lead():
  assert RadarDecision().step(40., 50., False, False, 8., 0)
  assert not RadarDecision().step(40., 50., False, False, 180., 0)
  d = RadarDecision()
  assert not any(d.step(0., 50., True, True, 1., 0) for _ in range(3))
  assert d.step(0., 50., True, True, 1., 0)


class Inputs(dict):
  def __init__(self):
    super().__init__(modelV2=NS(position=NS(x=[5.] * 33), orientation=NS(x=[0.] * 33), action=NS(desiredAcceleration=-1.)),
                     radarState=NS(leadOne=NS(status=False), radarErrors=NS(canError=False, radarFault=False,
                                   wrongConfig=False, radarUnavailableTemporary=False)),
                     carState=NS(canValid=True, canTimeout=False, gasPressed=False, brakePressed=False, gearShifter='drive',
                                 vEgo=7., vCruise=50., standstill=False, softHoldActive=0), carControl=NS(longActive=True),
                     selfdriveState=NS(experimentalMode=True, enabled=True), controlsState=NS(longControlState='pid'), liveTracks=NS())
    self.valid = dict.fromkeys(self, True)
    self.alive = self.valid.copy()
    self.logMonoTime = dict.fromkeys(self, 1_000_000_000)


@pytest.mark.parametrize('key,field,value', [('carControl','longActive',False), ('carState','gasPressed',True),
                                              ('carState','brakePressed',True), ('carState','gearShifter','park'),
                                              ('carState','canValid',False), ('carState','canTimeout',True),
                                              ('selfdriveState','experimentalMode',False), ('carState','vEgo',float('nan'))])
def test_reset(key, field, value):
  sm, d = Inputs(), controller()
  assert d.update(sm, 1_000_000_000, 0)
  setattr(sm[key], field, value)
  assert not d.update(sm, 1_000_000_001, 0)
  assert d.policy is None


@pytest.mark.parametrize('fault', ['stale', 'reverse', 'missing', 'track', 'can', 'nan', 'position', 'orientation'])
def test_freshness(fault):
  sm, d = Inputs(), controller()
  assert d.update(sm, 1_000_000_000, 0)
  assert d.update(sm, 1_000_000_001, 0) and d.policy.frames == 1
  if fault == 'stale':
    sm.logMonoTime['modelV2'] -= 200_000_000
  elif fault == 'reverse':
    sm.logMonoTime['radarState'] -= 1
  elif fault == 'missing':
    sm.valid['modelV2'] = False
  elif fault == 'track':
    sm.alive['liveTracks'] = False
  elif fault == 'can':
    sm['radarState'].radarErrors.radarFault = True
  elif fault == 'nan':
    sm['modelV2'].action.desiredAcceleration = float('nan')
  else:
    getattr(sm['modelV2'], fault).x.pop()
  assert not d.update(sm, 1_000_000_002, 0)
  assert d.policy is None


def test_target_selection_and_solver_reset():
  sm, d = Inputs(), controller()
  action = NS(desiredAcceleration=-1., shouldStop=False)
  assert d.select_target(True, .4, False, action, -2.) == (.4, False)
  assert d.update(sm, 1_000_000_000, 0)
  assert d.select_target(True, .4, False, action, -2.) == (-1., False)
  assert d.select_target(True, .4, False, action, -.6) == (-.6, False)
  assert d.select_target(True, -1.4, True, action, -.6) == (-1.4, True)
  action.shouldStop = True
  assert d.select_target(True, -1.4, False, action, -.6) == (-1.4, True)
  assert d.select_target(False, .4, False, action, -2.) == (.4, False)
  assert d.policy is None
  assert d.select_target(True, .4, False, action, -2.) == (.4, False)


@pytest.mark.parametrize('master', [False, True])
@pytest.mark.parametrize('model', [False, True])
@pytest.mark.parametrize('dec', [False, True])
def test_parent_child_selection(master, model, dec):
  selected = controller(enabled=dec, master=master, model=model)
  expected = (Pv5ModelRadarAssist if model else Pv5RadarDec if dec else type(None)) if master else type(None)
  assert type(selected) is expected


@pytest.mark.parametrize('experimental', [True, False])
@pytest.mark.parametrize('tracks', [1, 2, 3])
def test_model_assist_with_lead(experimental, tracks):
  sm, d = Inputs(), controller(enabled=False, model=True, tracks=tracks)
  sm['selfdriveState'].experimentalMode = experimental
  sm['radarState'].leadOne.status = True
  action = sm['modelV2'].action
  action.shouldStop = True
  assert d.update(sm, 1_000_000_000, 0)
  for model, mpc, expected in [(-.8, .3, -.8), (.2, -1.2, -1.2), (-.5, -1.5, -1.5), (.8, .5, .5),
                               (.1, .4, .1), (-3., .2, -2.), (-3., -2.5, -2.5)]:
    action.desiredAcceleration = model
    assert d.select_target(True, mpc, False, action, -2.) == (expected, False)
  assert d.select_target(True, .2, True, action, -.1) == (-.1, True)
  assert d.select_target(False, .2, False, action, -2.) == (.2, False)
  assert not d.ready


@pytest.mark.parametrize('key,field,value', [
  ('controlsState', 'longControlState', 'off'), ('controlsState', 'longControlState', 'starting'),
  ('controlsState', 'longControlState', 'stopping'), ('selfdriveState', 'enabled', False),
  ('carControl', 'longActive', False), ('carState', 'softHoldActive', 1), ('carState', 'vEgo', 0.),
  ('carState', 'standstill', True), ('carState', 'canTimeout', True), ('carState', 'brakePressed', True),
  ('carState', 'gasPressed', True), ('carState', 'gearShifter', 'reverse'),
])
def test_model_assist_resets(key, field, value):
  sm, d = Inputs(), controller(model=True)
  assert d.update(sm, 1_000_000_000, 0)
  setattr(sm[key], field, value)
  assert not d.update(sm, 1_000_000_001, 0)
  assert d.select_target(True, .2, False, sm['modelV2'].action, -2.) == (.2, False)


@pytest.mark.parametrize('fault', ['missing', 'nan', 'radar', 'reversed', 'stale', 'solver', 'bad_shape'])
def test_model_assist_faults(fault):
  sm, d = Inputs(), controller(model=True)
  assert d.update(sm, 1_000_000_000, 0)
  if fault == 'missing':
    sm.valid['liveTracks'] = False
  elif fault == 'nan':
    sm['modelV2'].action.desiredAcceleration = float('nan')
  elif fault == 'radar':
    sm['radarState'].radarErrors.radarUnavailableTemporary = True
  elif fault == 'reversed':
    sm.logMonoTime['modelV2'] -= 1
  elif fault == 'bad_shape':
    sm['modelV2'].position.x.pop()
  now = 1_200_000_001 if fault == 'stale' else 1_000_000_001
  assert d.update(sm, now, 0) == (fault == 'solver')
  assert d.select_target(fault != 'solver', .2, False, sm['modelV2'].action, -2.) == (.2, False)
  assert not d.ready
