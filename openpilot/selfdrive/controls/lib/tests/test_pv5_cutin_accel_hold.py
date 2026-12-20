from types import SimpleNamespace as NS

import math
import pytest

from openpilot.selfdrive.controls.lib.pv5_cutin_accel_hold import Pv5CutInAccelHold


def lead(track_id=7, d=20.0, path=2.2, vr=-4.0, *, status=True, measured=None):
  fields = dict(radar=True, radarTrackId=track_id, dRel=d, dPath=path, yRel=99.0, vRel=vr, status=status)
  if measured is not None:
    fields["measured"] = measured
  return NS(**fields)


def radar(side=None, front_id=90):
  return NS(leadOne=lead(front_id), leadTwo=lead(front_id + 1),
            leadsLeft=[] if side is None else [side], leadsRight=[])


def sample(n, *, d=None, path=None, track_id=7, vr=-4.0):
  return lead(track_id=track_id, d=20.0 - 0.15 * n if d is None else d,
              path=2.2 - 0.08 * n if path is None else path, vr=vr)


def update(state, n, side, a=0.5, *, active=True, radar_ns=None, now_ns=None):
  now_ns = (n + 1) * 50_000_000 if now_ns is None else now_ns
  radar_ns = now_ns if radar_ns is None else radar_ns
  return state.update(a, 15.0, radar(side), radar_ns, now_ns, active)


def confirm(state):
  return [update(state, n, sample(n)) for n in range(4)]


def test_requires_four_advancing_samples_and_uses_dpath_not_yrel():
  state = Pv5CutInAccelHold()
  values = confirm(state)
  assert values[:3] == pytest.approx([0.5] * 3)
  assert 0.0 <= values[3] < 0.5

  repeated = Pv5CutInAccelHold()
  now = 50_000_000
  for _ in range(8):
    assert repeated.update(0.5, 15, radar(sample(0)), now, now, True) == 0.5


def test_excludes_only_valid_front_ids_and_rejects_unmeasured_if_field_exists():
  state = Pv5CutInAccelHold()
  for n in range(5):
    now = (n + 1) * 50_000_000
    assert state.update(0.5, 15, radar(lead(track_id=90)), now, now, True) == 0.5
  state = Pv5CutInAccelHold()
  for n in range(5):
    now = (n + 1) * 50_000_000
    assert state.update(0.5, 15, radar(lead(measured=False)), now, now, True) == 0.5

  # An invalid (status false) front slot does not suppress an otherwise valid side ID.
  state = Pv5CutInAccelHold()
  for n in range(4):
    now = (n + 1) * 50_000_000
    rs = radar(sample(n), front_id=7)
    rs.leadOne.status = False
    out = state.update(0.5, 15, rs, now, now, True)
  assert out < 0.5


def test_outward_path_or_failed_geometry_clears_confirmation_and_releases():
  state = Pv5CutInAccelHold()
  held = confirm(state)[-1]
  now = 250_000_000
  outward = lead(d=19.4, path=2.4, vr=-4.0)
  released = update(state, 4, outward, now_ns=now)
  assert held <= released <= held + 0.051
  # No inherited latch: a geometry failure cannot keep reducing acceleration.
  for k in range(5, 9):
    now = k * 50_000_000
    out = update(state, k, lead(d=4.0, path=1.7, vr=-4.0), now_ns=now)
  assert out == 0.5


def test_missing_evidence_identity_swap_and_inactive_release_or_reset():
  state = Pv5CutInAccelHold()
  held = confirm(state)[-1]
  missing = update(state, 4, None, now_ns=250_000_000)
  assert held <= missing <= held + 0.051

  state = Pv5CutInAccelHold()
  held = confirm(state)[-1]
  swapped = update(state, 4, sample(4, track_id=8), now_ns=250_000_000)
  assert held <= swapped <= held + 0.051
  assert state.update(0.5, 15, radar(), 300_000_000, 300_000_000, False) == 0.5
  assert update(state, 5, sample(5)) == 0.5


def test_confirmation_has_nonrefreshing_065_second_maximum():
  state = Pv5CutInAccelHold()
  confirm(state)
  # Continue the same track with bounded closing motion. Confirmation time must
  # remain anchored to initial entry, even though fresh evidence keeps arriving.
  for i in range(4, 18):
    now = (i + 1) * 50_000_000
    side = lead(d=20.0 - 0.15 * i, path=2.2 - 0.08 * min(i, 3), vr=-4.0)
    out = update(state, i, side, now_ns=now)
    assert 0.0 <= out <= 0.5
  assert state._confirmed_ns is None
  assert state._expired_id == 7


def test_stale_clock_nonfinite_and_targets_are_positive_only():
  state = Pv5CutInAccelHold()
  assert math.isnan(state.update(float("nan"), 10, radar(), 1, 1, True))
  assert state.update(-0.3, 15, radar(sample(0)), 50_000_000, 50_000_000, True) == -0.3
  state = Pv5CutInAccelHold()
  assert state.update(0.2, 15, radar(sample(0)), 50_000_000, 250_000_001, True) == 0.2
  state = Pv5CutInAccelHold()
  for n in range(5):
    out = update(state, n, sample(min(n, 3)), a=0.02)
    assert 0.0 <= out <= 0.02


def test_100hz_loop_and_history_from_outside_the_corridor():
  state = Pv5CutInAccelHold()
  values = []
  for tick in range(21):
    k = tick // 5
    values.append(state.update(0.7, 15, radar(sample(k, path=2.7 - 0.10 * k)),
                               100_000_000 + k * 50_000_000, 100_000_000 + tick * 10_000_000, True))
  assert values[:15] == [0.7] * 15
  assert values[15:] == pytest.approx([0.7 - 0.015 * i for i in range(1, 7)])
  assert state.update(-0.15, 15, radar(sample(4)), 300_000_000, 310_000_000, True) == -0.15


@pytest.mark.parametrize("fault", ["off", "invalid", "brakePressed", "gasPressed", "standstill", "softHoldActive",
                                   "rightBlinker", "fcw", "shouldStop", "experimentalMode", "radarFault",
                                   "laneChangeState", "gearShifter", "stale", "canTimeout", "negative"])
def test_guard_resets_on_driver_fault_or_mode_change(fault):
  from openpilot.selfdrive.controls.lib.pv5_cutin_control import Pv5AccelerationGuard

  class Inputs(dict):
    def all_checks(self, services):
      return self.valid

  sm = Inputs(carState=NS(vEgo=5, canValid=True, canTimeout=False, gearShifter="drive", standstill=False,
                          cruiseState=NS(standstill=False), softHoldActive=0, brakePressed=False, gasPressed=False,
                          leftBlinker=False, rightBlinker=False),
              modelV2=NS(meta=NS(laneChangeState="off")), selfdriveState=NS(experimentalMode=False),
              longitudinalPlan=NS(aTarget=0.7, shouldStop=False, fcw=False), radarState=radar())
  rs = sm["radarState"]
  rs.radarErrors = NS(canError=False, radarFault=False, wrongConfig=False, radarUnavailableTemporary=False)
  rs.pv5LeadAmbiguous = sm.valid = True
  rs.mdMonoTime = rs.carStateMonoTime = 1_000_000_000
  sm.logMonoTime = dict.fromkeys(sm, rs.mdMonoTime)
  guard = Pv5AccelerationGuard()
  assert guard.apply(0.5, sm, 1_000_000_000, True) == 0.5
  assert guard.apply(0.5, sm, 1_010_000_000, True) == pytest.approx(0.485)
  if fault == "invalid":
    sm.valid = False
  elif fault == "stale":
    sm.logMonoTime["radarState"] -= 161_000_000
  elif fault == "gearShifter":
    sm["carState"].gearShifter = "reverse"
  elif fault == "laneChangeState":
    sm["modelV2"].meta.laneChangeState = "preLaneChange"
  elif fault not in ("off", "negative"):
    target = next(x for x in (*sm.values(), rs.radarErrors) if hasattr(x, fault))
    setattr(target, fault, True)
  a = -1.2 if fault == "negative" else 0.5
  after = guard.apply(a, sm, 1_020_000_000, fault != "off")
  if fault in ("rightBlinker", "laneChangeState"):
    assert after == pytest.approx(0.495)
    assert guard.apply(a, sm, 1_030_000_000, True) == a
  else:
    assert after == a


def test_passing_car_with_old_path_shift_cannot_trigger_from_flat_recent_track():
  state = Pv5CutInAccelHold()
  for i, offset in enumerate((2.55, 2.84, 2.69, 2.70, 2.50, 2.50, 2.50, 2.50, 2.50, 2.65)):
    # Closing TTC qualifies only after the lateral displacement has stopped.
    side = lead(d=23.0 - 0.40 * i, path=-offset, vr=-4.0)
    assert update(state, i, side) == 0.5
