from collections import UserDict
from types import SimpleNamespace as NS

import pytest

from openpilot.common import pv5_charge_display as charge

STEP = 200_000_000


def frames(current=-300, bus=0):
  voltage = bytearray(32)
  voltage[16:18] = (400).to_bytes(2, 'little')
  current_frame = bytearray(32)
  current_frame[8:10] = current.to_bytes(2, 'little', signed=True)
  return [(charge.VOLTAGE_ADDRESS, voltage, bus), (charge.CURRENT_SOC_ADDRESS, current_frame, bus)]


def activate(observer):
  for i in range(1, 17):
    stamp = i * STEP
    first, second = frames()
    assert observer.update([(stamp, [first])], stamp, True) == 0
    active = observer.update([(stamp + 10_000_000, [second])], stamp + 10_000_000, True)
    assert active == (stamp if i == 16 else 0)
  return stamp


def test_can_charge_dwell_hold_and_requalification():
  observer = charge.ChargeInputObserver()
  stamp = activate(observer) + STEP
  assert observer.update([(stamp, frames(current=-5))], stamp, True) == stamp
  stamp += STEP
  assert observer.update([(stamp, frames(current=0))], stamp, True) == 0
  assert observer.update([(stamp + STEP, frames())], stamp + STEP, True) == 0
  assert observer.update([(stamp + 2*STEP, frames())], stamp + 2*STEP, False) == 0


@pytest.mark.parametrize('case', ['stale', 'drive', 'future', 'wrong_bus', 'malformed', 'voltage_missing', 'clock_reversed'])
def test_bad_can_input_revokes_charge_display(case):
  observer = charge.ChargeInputObserver()
  stamp = activate(observer)
  now = stamp + charge.CAN_POWER_TTL_NS
  batch = []
  if case == 'stale':
    batch = [(stamp, frames())]
  elif case == 'future':
    batch = [(now + 1, frames())]
  elif case == 'wrong_bus':
    batch = [(now - 1, frames(bus=2))]
  elif case == 'malformed':
    batch = [(now - 1, [(charge.CURRENT_SOC_ADDRESS, bytes(7), 0)])]
  elif case == 'voltage_missing':
    batch = [(now - 1, frames()[1:])]
  elif case == 'clock_reversed':
    now = stamp - 1
  assert observer.update(batch, now, case != 'drive') == 0
  assert not charge.can_charge_active(NS(pv5ChargeInputMonoTime=stamp), now)


def test_display_requires_fresh_disabled_stationary_pv5(monkeypatch):
  monkeypatch.setattr(charge, 'charge_hardware_supported', lambda: True)
  cp = NS(carFingerprint='KIA_PV5', notCar=False, passive=False)
  cs = NS(gearShifter='park', canValid=True, canTimeout=False, standstill=True, vEgo=0.05, vEgoRaw=0.0,
          gasPressed=False, stockAeb=False, cruiseState=NS(enabled=False))
  cc = NS(enabled=False, latActive=False, longActive=False)
  ss = NS(enabled=False, active=False, state='disabled')
  sm = UserDict(carState=cs, carControl=cc, selfdriveState=ss)
  sm.logMonoTime = dict.fromkeys(sm, 2_000_000_000)
  sm.valid = dict.fromkeys(sm, True)
  assert charge.charge_display_parked(sm, 2_000_000_000, cp)
  assert not charge.charge_display_parked(sm, 2_250_000_000, cp)
  for obj, key, bad in ((cp, 'passive', True), (cp, 'notCar', True), (cp, 'carFingerprint', 'OTHER'),
                        (cs, 'gearShifter', 'drive'), (cs, 'vEgoRaw', 0.11), (cs, 'vEgo', float('nan')),
                        (cs, 'canTimeout', True), (cs, 'standstill', False), (cs, 'gasPressed', True),
                        (cc, 'latActive', True), (ss, 'active', True)):
    old = getattr(obj, key)
    setattr(obj, key, bad)
    assert not charge.charge_display_parked(sm, 2_000_000_000, cp)
    setattr(obj, key, old)
  monkeypatch.setattr(charge, 'charge_hardware_supported', lambda: False)
  assert not charge.charge_display_parked(sm, 2_000_000_000, cp)
