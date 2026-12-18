"""PC-only regression for the PV5 steering-limit advisory, not vehicle validation."""
import pytest

from openpilot.cereal import log
from openpilot.common.hud_driving_feedback import pv5_steering_warning, DrivingPopupSlide
from openpilot.selfdrive.selfdrived.pv5_steering_risk import SteeringRisk

T = 10_000_000_000


class Messages(dict):
  def __init__(self, direction=1, req=80., out=70., measured=68.):
    super().__init__((k, log.Event.new_message().init(k)) for k in (
      'carParams', 'carControl', 'controlsState', 'carState', 'carOutput', 'modelV2'))
    self['selfdriveState'] = log.SelfdriveState.new_message()
    self.valid = dict.fromkeys(self, True)
    self.alive = self.valid.copy()
    self.logMonoTime = dict.fromkeys(self, T)
    self.recv_time = dict.fromkeys(self, 10.)
    self.direction = direction
    self.tracker = SteeringRisk(175.)
    cp = self['carParams']
    cp.brand, cp.carFingerprint, cp.steerControlType = 'hyundai', 'KIA_PV5', 'angle'
    self['controlsState'].lateralControlState.init('angleState').active = True
    self['carControl'].latActive = True
    self['carControl'].actuators.steeringAngleDeg = direction * req
    self['carOutput'].actuatorsOutput.steeringAngleDeg = direction * out
    cs = self['carState']
    cs.canValid, cs.vEgo, cs.gearShifter, cs.steeringAngleDeg = True, 8., 'drive', direction * measured
    md = self['modelV2']
    md.laneLineProbs = [0., .9, .9, 0.]
    for line in md.init('laneLines', 4):
      line.x, line.y = [0.], [0.]
    md.meta.pv5LaneHeightApplied = True

  def tick(self, n, distance, *, frame=None, age=0):
    now = T + n * 50_000_000
    for k in self:
      self.logMonoTime[k], self.recv_time[k] = now, now * 1e-9
    md = self['modelV2']
    md.frameId = n if frame is None else frame
    md.timestampEof = T + md.frameId * 50_000_000 - age
    md.laneLines[1].y[0] = -1.9
    md.laneLines[2].y[0] = 1.7
    md.laneLines[2 if self.direction > 0 else 1].y[0] = distance * self.direction - .1
    bit = self.tracker.update(self, self['carState'], self.valid['carState'], now, now, now)
    self['selfdriveState'].pv5SteeringLimitRisk = bit
    return pv5_steering_warning(self, now * 1e-9)


@pytest.mark.parametrize('direction', [-1, 1])
@pytest.mark.parametrize('angles', [(80, 70, 68), (185, 175, 160), (175, 175, 175)])
@pytest.mark.parametrize('mode', [1, 2])
def test_closing_outside_line(direction, angles, mode):
  sm = Messages(direction, *angles)
  sm['controlsState'].lateralControlMode = mode
  assert [sm.tick(i, d) for i, d in enumerate([1.4, 1.37, 1.34])] == [0, 0, 3]
  with log.SelfdriveState.from_bytes(sm['selfdriveState'].to_bytes()) as state:
    assert state.pv5SteeringLimitRisk
  assert '직접 조향하세요' in DrivingPopupSlide().update(10.1, warning=3).text
  assert sm.tick(3, 1.32) == 3
  sm['carState'].steeringPressed = True
  assert sm.tick(4, 1.3) == 0


@pytest.mark.parametrize('angles', [(80, 79, 70), (80, 70, 79), (80, -60, 60), (40, 60, 65),
                                    (float('nan'), 70, 70), (80, float('inf'), 70), (80, 70, float('nan'))])
def test_no_evidence_of_output_shortfall(angles):
  sm = Messages(1, *angles)
  assert not any(sm.tick(i, 1.05) for i in range(8))


@pytest.mark.parametrize('distances', [[1.5] * 5, [1.35, 1.34, 1.33, 1.32], [1.08, 1.12, 1.16, 1.2],
                                       [1.8, 1.77, 1.74], [1.6, 1.58, 1.01, 1.39], [float('nan')] * 4])
def test_no_closing_threat(distances):
  sm = Messages()
  assert not any(sm.tick(i, d) for i, d in enumerate(distances))


@pytest.mark.parametrize('fault', ['inactive', 'gear', 'blink', 'steer', 'fault', 'can', 'timeout', 'stop',
                                   'change', 'desire', 'quality', 'line', 'repeat', 'stale', 'other', 'wrong_side',
                                   'carState', 'carControl', 'modelV2', 'carOutput', 'selfdriveState', 'controlsState'])
def test_gates(fault):
  sm = Messages()
  cs, md = sm['carState'], sm['modelV2']
  assert [sm.tick(n, 1.04) for n in range(3)] == [0, 0, 3]
  if fault in sm:
    sm.valid[fault] = False
  elif fault == 'inactive':
    sm['carControl'].latActive = False
  elif fault == 'gear':
    cs.gearShifter = 'reverse'
  elif fault == 'blink':
    cs.rightBlinker = True
  elif fault == 'steer':
    cs.steeringPressed = True
  elif fault == 'fault':
    cs.steerFaultTemporary = True
  elif fault == 'can':
    cs.canValid = False
  elif fault == 'timeout':
    cs.canTimeout = True
  elif fault == 'stop':
    cs.standstill = True
  elif fault == 'change':
    md.meta.laneChangeState = 'laneChangeStarting'
  elif fault == 'desire':
    md.meta.desire = 'turnRight'
  elif fault == 'quality':
    md.laneLineProbs[2] = .5
  elif fault == 'line':
    md.laneLines[2].x = []
  elif fault == 'other':
    sm['carParams'].carFingerprint = 'OTHER'
  elif fault == 'wrong_side':
    sm.direction = -1
    sm.tracker = SteeringRisk(175.)
  if fault == 'repeat':
    sm.tracker = SteeringRisk(175.)
  assert not any(sm.tick(n, 1.03, frame=3 if fault == 'repeat' else n,
                         age=201_000_000 if fault == 'stale' else 0) for n in range(3, 9))


def test_original_cap_warning_independent_of_lane_evidence():
  sm = Messages(-1, 185, 175, 174)
  sm.valid['modelV2'] = False
  assert sm.tick(0, 1.8) == 3
  assert not sm['selfdriveState'].pv5SteeringLimitRisk


def test_clear_and_fresh_reentry():
  sm = Messages()
  assert [sm.tick(n, 1.05) for n in range(3)] == [0, 0, 3]
  sm['carControl'].actuators.steeringAngleDeg = 70.
  assert sm.tick(3, 1.05) == 0
  sm['carControl'].actuators.steeringAngleDeg = 80.
  assert [sm.tick(n, 1.05) for n in range(4, 7)] == [0, 0, 3]


def test_loss_of_steering_risk_freshness_and_no_reuse():
  sm = Messages()
  for n in range(3):
    sm.tick(n, 1.05)
  assert pv5_steering_warning(sm, 10.101) == 3
  sm.logMonoTime['selfdriveState'] -= 201_000_000
  assert pv5_steering_warning(sm, 10.101) == 0
  assert [sm.tick(n, 1.05) for n in (9, 10, 11)] == [0, 0, 3]


def test_repeated_ticks_do_not_count_as_new_camera_evidence():
  sm = Messages()
  assert [sm.tick(n, 1.05, frame=0) for n in range(3)] == [0, 0, 0]


def test_publish_and_sound_once_with_unchanged_steering():
  import ast
  from pathlib import Path
  from types import SimpleNamespace as NS
  from openpilot.selfdrive.selfdrived.tests.test_pv5_scc_warning import sound_engine, sound_state
  from openpilot.cereal import car

  tree = ast.parse((Path(__file__).resolve().parents[1] / 'selfdrived.py').read_text(encoding='utf8'))
  publish = next(node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == 'publish_selfdriveState')
  sm = Messages()
  owner = NS(sm=sm, car_state_valid=True, pv5_steering_risk=SteeringRisk(175.))
  start = next(i for i, node in enumerate(publish.body) if isinstance(node, ast.Assign) and getattr(node.targets[0], 'id', '') == 'risk')
  code = compile(ast.Module(body=publish.body[start:start + 2], type_ignores=[]), 'publish-steering-advisory', 'exec')
  engine = sound_engine()
  for n, distance in enumerate((1.4, 1.37, 1.34, 1.31, 1.28)):
    sm.tick(n, distance)
    now = owner.car_state_mono_time = sm.logMonoTime['carState']
    ss = sm['selfdriveState'] = log.SelfdriveState.new_message()
    before = sm['carControl'].to_dict(), sm['carOutput'].to_dict()
    exec(code, dict(self=owner, CS=sm['carState'], ss=ss, ss_msg=NS(logMonoTime=now), REPLAY=False, boot_time_ns=lambda: now))
    assert before == (sm['carControl'].to_dict(), sm['carOutput'].to_dict())
    warning = pv5_steering_warning(sm, now * 1e-9)
    assert warning == (3 if n >= 2 else 0)
    if warning:
      engine.get_audible_alert(sound_state('pv5SccDecelSilent/warning', car.CarControl.HUDControl.AudibleAlert.none),
                               steering_limit=True)
      assert bool(engine.get_sound_data(8).any()) == (n == 2)


@pytest.mark.parametrize('direction', (-1, 1))
def test_unreliable_line_requires_sustained_over_cap_and_large_deficit(direction):
  sm = Messages(direction, 200, 145, 55)
  sm['modelV2'].laneLineProbs = [0., .02, .02, 0.]
  assert [sm.tick(n, 1.9) for n in range(6)] == [0, 0, 0, 0, 3, 3]
  sm['carState'].steeringPressed = True
  assert sm.tick(6, 1.9) == 0
  sm['carState'].steeringPressed = False
  assert [sm.tick(n, 1.9) for n in range(7, 11)] == [0] * 4


@pytest.mark.parametrize('angles', [(170, 140, 60), (180, 166, 166), (190, 60, 50), (190, 145, -20)])
def test_no_weak_line_override_for_ordinary_lag_or_reversal(angles):
  sm = Messages(1, *angles)
  sm['modelV2'].laneLineProbs = [0., .02, .02, 0.]
  assert not any(sm.tick(n, 1.02) for n in range(10))
