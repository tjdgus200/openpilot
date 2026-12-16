from types import SimpleNamespace as NS

import numpy as np
import pytest

from openpilot.selfdrive.controls.lib import pv5_entry_preview as preview
from opendbc.car.hyundai.values import HyundaiFlags


def test_startup_scope():
  cp = NS(carFingerprint='KIA_PV5', brand='hyundai', notCar=False, passive=False, openpilotLongitudinalControl=True,
          flags=HyundaiFlags.CANFD | HyundaiFlags.CAMERA_SCC)
  calls = []
  params = NS(get_bool=lambda k: calls.append(k) or True)
  assert preview.make_preview(cp, NS(get_bool=lambda k: False)) is None
  assert isinstance(preview.make_preview(cp, params), preview.EntryPreview)
  for key, bad in [('notCar', True), ('passive', True), ('brand', 'other'), ('openpilotLongitudinalControl', False),
                   ('carFingerprint', 'OTHER'), ('flags', HyundaiFlags.CANFD)]:
    assert preview.make_preview(NS(**{**vars(cp), key: bad}), params) is None
  assert calls == ['Pv5CutInMpcPreview']


class Messages(dict):
  def all_checks(self, keys):
    return self.valid


def inputs(now):
  errors = NS(canError=False, radarFault=False, wrongConfig=False, radarUnavailableTemporary=False)
  sm = Messages(carState=NS(gearShifter='drive', canValid=True, canTimeout=False, vEgo=20., standstill=False,
                            cruiseState=NS(standstill=False), softHoldActive=False, gasPressed=False, brakePressed=False,
                            leftBlinker=False, rightBlinker=False),
                radarState=NS(mdMonoTime=now, carStateMonoTime=now, radarErrors=errors),
                liveTracks=NS(pv5FrontScanMonoTime=now, errors=NS(**vars(errors)), points=[]),
                modelV2=NS(timestampEof=now, meta=NS(laneChangeState='off'), position=NS(x=list(range(33)), y=[0.] * 33)),
                carControl=NS(longActive=True), selfdriveState=NS(enabled=True, experimentalMode=False))
  sm.logMonoTime = dict.fromkeys(preview._INPUTS, now)
  sm.valid = True
  return sm


@pytest.mark.parametrize('fault', [
  'disabled', 'invalid', 'reverse', 'gasPressed', 'brakePressed', 'leftBlinker', 'rightBlinker', 'standstill',
  'canTimeout', 'softHoldActive', 'radar', 'tracks', 'model', 'scan', 'old', 'future', 'longOff', 'blended', 'laneChange',
])
def test_invalid_resets_history(monkeypatch, fault):
  now = 1_000_000_000
  monkeypatch.setattr(preview.time, 'monotonic_ns', lambda: now)
  p = preview.EntryPreview()
  sm = inputs(now)
  p.observe(sm, True)
  assert p.scan == now
  p.starts[(60, 1)] = now
  p.entries = ((60, 1, .4, 20., -6., 14., now),)
  now += 10_000_000
  if fault == 'invalid':
    sm.valid = False
  elif fault == 'reverse':
    sm['carState'].gearShifter = 'reverse'
  elif fault == 'radar':
    sm['radarState'].radarErrors.radarFault = True
  elif fault == 'tracks':
    sm['liveTracks'].errors.canError = True
  elif fault == 'model':
    sm['modelV2'].timestampEof = 0
  elif fault == 'scan':
    sm['liveTracks'].pv5FrontScanMonoTime = 0
  elif fault == 'old':
    now += 100_000_000
  elif fault == 'future':
    sm.logMonoTime['carControl'] = now + 1
  elif fault == 'longOff':
    sm['carControl'].longActive = False
  elif fault == 'blended':
    sm['selfdriveState'].experimentalMode = True
  elif fault == 'laneChange':
    sm['modelV2'].meta.laneChangeState = 'laneChangeStarting'
  elif fault != 'disabled':
    setattr(sm['carState'], fault, True)
  p.observe(sm, fault != 'disabled')
  assert not p.starts and not p.entries and not p.scan and not p.applied


def test_scan_reuse_and_regression(monkeypatch):
  now = 1_000_000_000
  monkeypatch.setattr(preview.time, 'monotonic_ns', lambda: now)
  sm = inputs(now)
  p = preview.EntryPreview()
  calls = []
  p.tracker.update = lambda *args: calls.append(args[-1]) or ()
  for _ in range(4):
    p.observe(sm, True)
    now += 10_000_000
  assert calls == [1_000_000_000]
  sm['liveTracks'].pv5FrontScanMonoTime -= 1
  p.observe(sm, True)
  assert not p.scan


def test_taper_and_stronger_obstacle_and_handover():
  p = preview.EntryPreview()
  lead = NS(status=False, radarTrackId=60)
  radar = NS(leadOne=NS(status=False), leadTwo=lead)
  ts = np.arange(0., 6., .25)
  base = np.full((len(ts), 4), 500.)
  base[8, 0] = 10.
  def result(stamp, uid=1):
    p.tick = stamp
    p.entries = ((60, uid, .8, 18., -6., 14., stamp),)
    return p.constrain(base, ts, radar, 20., 100., lambda v: v ** 2 / 5.)
  first = result(1_000_000_000)
  full = result(1_300_000_000)
  assert first.shape[1] == 5 and np.array_equal(first[:, :4], base)
  assert np.array_equal(full[ts < .8, 4], base[ts < .8].min(axis=1))
  assert full[8, 4] == 10. and np.all(full.min(axis=1) <= base.min(axis=1))
  assert np.any(full[:, 4] < first[:, 4])
  assert np.array_equal(result(1_350_000_000, 2), first)
  lead.status = True
  assert result(1_400_000_000, 2) is base and not p.starts and not p.applied
