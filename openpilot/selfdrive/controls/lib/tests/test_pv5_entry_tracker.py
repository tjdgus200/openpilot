from types import SimpleNamespace as NS

import pytest

from openpilot.selfdrive.controls.lib.pv5_entry_tracker import EntryTracker


def frame(tracker, i, *, source='frontRadar', key=60, duplicate=False, measured=True,
          speed=-6., lateral=None, distance=None, path=0., invalid=False):
  stamp = 2_000_000_000 + i * 50_000_000
  p = NS(trackId=key, measured=measured, radarSource=source, vRel=speed,
         dRel=28. + speed * .05 * i if distance is None else distance,
         yRel=3.2 - .09 * i if lateral is None else lateral)
  model = NS(position=NS(x=[3. * x for x in range(33)], y=[path] * (32 if invalid else 33)))
  return tracker.update(NS(points=[p, p] if duplicate else [p]), model, 20., stamp + 10_000_000, stamp)


def test_measured_closing_entry_and_reuse():
  tracker = EntryTracker()
  rows = [frame(tracker, i) for i in range(17)]
  assert not any(rows[:9])
  assert rows[-1] and rows[-1][0][0] == 60
  assert not frame(tracker, 17, distance=5.)
  assert not frame(tracker, 18)
  assert not frame(tracker, 19, key=59)


@pytest.mark.parametrize('case', [
  dict(key=31), dict(key=64), dict(source='scc'), dict(source='corner235'), dict(measured=False),
  dict(speed=-.5), dict(speed=-2.), dict(speed=-20.), dict(lateral=2.), dict(distance=20.),
  dict(duplicate=True), dict(path=float('nan')), dict(path=3.), dict(invalid=True),
])
def test_reject_non_entries_and_malformed_input(case):
  tracker = EntryTracker()
  assert not any(frame(tracker, i, **case) for i in range(20))


@pytest.mark.parametrize('fault', [dict(duplicate=True), dict(invalid=True), dict(measured=False), dict(source='scc')])
def test_fault_discards_evidence(fault):
  tracker = EntryTracker()
  assert any(frame(tracker, i) for i in range(16))
  assert not frame(tracker, 16, **fault)
  assert not frame(tracker, 17)


def test_backward_clock_and_gap_discard_evidence():
  for next_frame in (14, 15, 20):
    tracker = EntryTracker()
    for i in range(16):
      result = frame(tracker, i)
    assert result
    assert not frame(tracker, next_frame)
    assert not frame(tracker, next_frame + 1)


def test_expiring_outer_sample_does_not_erase_recent_approach():
  tracker = EntryTracker()
  for i in range(22):
    assert not frame(tracker, i, lateral=3.1 - .005 * i)
  hits = [frame(tracker, i, lateral=2.99 - .1 * (i - 21)) for i in range(22, 33)]
  assert hits[-1] and hits[-1][0][0] == 60
