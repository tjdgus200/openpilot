from types import SimpleNamespace as NS

import pytest

from openpilot.cereal import car, log
from openpilot.common.realtime import DT_CTRL
from openpilot.common.pv5_lane_mount import body_offset
from openpilot.selfdrive.controls.lib.desire_lib.lever import LaneCrossing
from openpilot.selfdrive.controls.lib.desire_lib.pv5_blinker import pv5_initial_boundary_distance
from openpilot.selfdrive.controls.lib.ldw import LaneDepartureWarning
from openpilot.selfdrive.selfdrived import selfdrived
from openpilot.selfdrive.selfdrived.alertmanager import AlertManager
from openpilot.selfdrive.selfdrived.events import EVENTS, ET, Events
from openpilot.selfdrive.selfdrived.pv5_lane_startup import LaneStartupCheck


def sample(i, dl=0., dr=0.):
  t = 1_000_000_000 + i * 50_000_000
  geo = NS(monoTime=t - 5_000_000, left=NS(quality=3, position=-1.7), right=NS(quality=3, position=1.7))
  cs = NS(gearShifter='drive', canValid=True, canTimeout=False, vEgo=15., leftBlinker=False, rightBlinker=False,
          steeringAngleDeg=0., pv5OemLaneGeometry=geo)
  m = NS(timestampEof=t, meta=NS(pv5LaneHeightApplied=True, laneChangeState='off', desire='none', desirePrediction=[.5]*8),
         laneLines=[NS(x=[0.], y=[y]) for y in (-5., -1.8+dl, 1.6+dr, 5.)], laneLineProbs=[.9]*4)
  return t + 40_000_000, cs, m


def observe(check, row):
  return check.observe(*row, car_valid=True, model_valid=True)


@pytest.mark.parametrize('dl,dr,warn', [(0., 0., False), (.19, .19, False), (-.21, 0., True), (0., .21, True),
                                        (-.16, .16, True), (.16, -.16, True), (.21, .21, True)])
def test_window(dl, dr, warn):
  check = LaneStartupCheck()
  hits = [i for i in range(250) if observe(check, sample(i, dl, dr))]
  assert check.done and hits == ([100] if warn else [])


@pytest.mark.parametrize('fault', ['angle', 'blink', 'gear', 'speed', 'can', 'timestamp', 'quality', 'off', 'desire',
                                   'confidence', 'future', 'nan', 'old', 'change', 'repeated'])
def test_no_advisory_for_invalid_or_missing_evidence(fault):
  check = LaneStartupCheck()
  for i in range(150):
    now, cs, m = sample(i, .4)
    if fault == 'angle':
      cs.steeringAngleDeg = 10.
    elif fault == 'blink':
      cs.leftBlinker = True
    elif fault == 'gear':
      cs.gearShifter = 'park'
    elif fault == 'speed':
      cs.vEgo = 7.
    elif fault == 'can':
      cs.canValid = False
    elif fault == 'timestamp':
      cs.pv5OemLaneGeometry.monoTime -= 70_000_000
    elif fault == 'quality':
      cs.pv5OemLaneGeometry.left.quality = 2
    elif fault == 'off':
      m.meta.pv5LaneHeightApplied = False
    elif fault == 'desire':
      m.meta.desire = 'turnLeft'
    elif fault == 'confidence':
      m.laneLineProbs[1] = .79
    elif fault == 'future':
      m.timestampEof = now + 1
    elif fault == 'nan':
      m.laneLines[2].y[0] = float('nan')
    elif fault == 'old':
      m.timestampEof = now - 210_000_000
    elif fault == 'change':
      m.meta.laneChangeState = 'laneChangeStarting'
    elif fault == 'repeated':
      cs.pv5OemLaneGeometry.monoTime = 995_000_000
    assert not observe(check, (now, cs, m))
  assert not check.done


def test_gap_outlier_duplicate_expiry():
  check = LaneStartupCheck()
  for i in range(90):
    assert not observe(check, sample(i, .4))
  for i in range(401, 502):
    row = sample(i, .4 if i == 420 else 0.)
    assert not observe(check, row)
    assert not observe(check, row)
  assert check.done and len(check.samples) == 101
  check = LaneStartupCheck()
  assert not observe(check, sample(0))
  assert not observe(check, sample(6001, .4))
  assert check.done and len(check.samples) == 1


def test_short_interruption_and_sample_minimum():
  check = LaneStartupCheck()
  for i in range(59):
    assert not observe(check, sample(i * 4, .4))
  assert observe(check, sample(236, .4))


def test_warning_event_only(monkeypatch):
  class Messages(dict):
    alive = valid = {'modelV2': True}
    logMonoTime = {}
  monkeypatch.setattr(selfdrived, 'REPLAY', True)
  ctx = NS(pv5_lane_startup=LaneStartupCheck(), sm=Messages(), events=Events(), car_state_valid=True)
  for i in range(110):
    now, cs, m = sample(i, .4)
    ctx.sm['modelV2'] = m
    ctx.car_state_mono_time = ctx.sm.logMonoTime['modelV2'] = now
    selfdrived.SelfdriveD.update_pv5_lane_startup(ctx, cs)
  event = log.OnroadEvent.EventName.pv5LaneGeometryMismatch
  assert ctx.events.names == [event]
  assert set(EVENTS[event]) == {ET.PERMANENT}
  alert, = ctx.events.create_alerts([ET.PERMANENT])
  assert alert.audible_alert == car.CarControl.HUDControl.AudibleAlert.none
  assert alert.alert_text_1 == '순정·모델 차선 불일치'
  assert alert.alert_size == log.SelfdriveState.AlertSize.mid
  assert alert.duration == int(4 / DT_CTRL)
  manager = AlertManager()
  manager.add_many(200, [alert])
  manager.process_alerts(200 + alert.duration - 1, {ET.WARNING})
  assert manager.current_alert == alert
  manager.process_alerts(200 + alert.duration + 1, set())
  assert manager.current_alert != alert


def test_body_distances_and_legacy():
  _, cs, m = sample(0)
  assert body_offset(NS(), .04) == .04
  for active in (True, False):
    _, cs, m = sample(0)
    m.meta.pv5LaneHeightApplied = active
    assert pv5_initial_boundary_distance(m, True) == pytest.approx(1.7 if active else 1.8)
    assert pv5_initial_boundary_distance(m, False) == pytest.approx(1.7 if active else 1.6)
    m.laneLines[1].y[0], m.laneLines[2].y[0] = -1.15, 1.01
    warning = LaneDepartureWarning()
    warning.update(600, m, cs, NS(latActive=False))
    assert (warning.left, warning.right) == (active, not active)
    crossing = LaneCrossing()
    m.laneLines[1].y[0] = -1.05
    assert crossing.update(m, True) < 0
    m.laneLines[1].y[0] = -3.
    assert (crossing.update(m, True) == 0.) == active
