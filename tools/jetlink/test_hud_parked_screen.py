import ast
import json
from pathlib import Path
from types import SimpleNamespace as NS
import time

import pytest

from hud_protocol import SnapshotBuilder, age_warning_packet, encode_snapshot
from openpilot.common import pv5_charge_display, pv5_parked_dashcam


def test_timer_requires_600_seconds_of_overlapping_fresh_park_evidence():
  timer = pv5_parked_dashcam.ParkedScreenTimeout()
  epoch = 10**12
  step = 10**8
  lifetime = 2 * step
  for sample in range(6000):
    assert not timer.update(epoch + sample * step, lifetime)
  off = epoch + 6000 * step
  assert timer.update(off, lifetime)
  assert timer.update(off + step, lifetime)
  assert not timer.update(off + 3 * step, lifetime)  # Previous lease expired.
  assert not timer.update(off + 2 * step, lifetime)  # Clock reversal.
  assert not timer.update(off + 2 * step, 0)


@pytest.mark.parametrize('fault', ('option_off', 'other_car', 'not_car', 'passive', 'reverse', 'motion',
                                  'invalid_can', 'gas', 'active_control', 'critical', 'visible_alert', 'stale', 'offroad',
                                  'charging_without_ack', 'charging_with_ack'))
def test_source_restarts_after_loss_of_confirmed_parked_dashcam(monkeypatch, fault):
  builder = object.__new__(SnapshotBuilder)
  builder.parked_screen_off_enabled = True
  builder.parked_screen_timeout = pv5_parked_dashcam.ParkedScreenTimeout()
  builder.steering_car_params = NS(carFingerprint='KIA_PV5', notCar=False, passive=False)
  monkeypatch.setattr(pv5_parked_dashcam, 'supported', lambda replay=False: True)
  monkeypatch.setattr(pv5_parked_dashcam, 'SCREEN_OFF_DELAY_NS', 100_000_000)
  services = dict(
    carState=NS(gearShifter='park', canValid=True, canTimeout=False, standstill=True,
                vEgo=0., vEgoRaw=0., gasPressed=False, stockAeb=False, cruiseState=NS(enabled=False)),
    carControl=NS(enabled=False, latActive=False, longActive=False),
    selfdriveState=NS(parkedDashcamRequested=True, enabled=False, active=False, state='disabled',
                      alertStatus='normal', alertSize='none'),
    parkedDashcamState=NS(inferencePaused=True), deviceState=NS(started=True),
  )

  class SubMaster(dict):
    logMonoTime = {}
    recv_time = {}
    valid = dict.fromkeys(services, True)
    alive = dict.fromkeys(services, True)

  builder.sm = SubMaster(services)

  def evaluate(offset, stale=False, suspend_ns=0):
    boot_now = 100_000_000_000 + offset + suspend_ns
    sent = 40. + offset / 1e9  # Deliberately a different clock domain.
    source_now = round(sent * 1e9)
    builder.sm.logMonoTime = dict.fromkeys(services, source_now - 50_000_000)
    builder.sm.recv_time = dict.fromkeys(services, sent - .05)
    if stale:
      builder.sm.logMonoTime['parkedDashcamState'] = source_now - pv5_parked_dashcam.FRESH_NS
    return builder.parked_screen_off_deadline(sent, boot_now)

  assert evaluate(0) is None
  assert evaluate(100_000_000) == 100_300_000_000
  changes = {
    'option_off': (builder, 'parked_screen_off_enabled', False),
    'other_car': (builder.steering_car_params, 'carFingerprint', 'OTHER'),
    'not_car': (builder.steering_car_params, 'notCar', True),
    'passive': (builder.steering_car_params, 'passive', True),
    'reverse': (services['carState'], 'gearShifter', 'reverse'),
    'motion': (services['carState'], 'vEgoRaw', .3),
    'invalid_can': (services['carState'], 'canValid', False),
    'gas': (services['carState'], 'gasPressed', True),
    'active_control': (services['carControl'], 'latActive', True),
    'critical': (services['selfdriveState'], 'alertStatus', 'critical'),
    'visible_alert': (services['selfdriveState'], 'alertSize', 'small'),
    'offroad': (services['deviceState'], 'started', False),
    'charging_without_ack': (services['parkedDashcamState'], 'inferencePaused', False),
  }
  if fault.startswith('charging_'):
    services['carState'].pv5ChargeInputMonoTime = 100_150_000_000
  if fault == 'charging_with_ack':
    assert evaluate(200_000_000) == 100_400_000_000
    # MONOTONIC resumes with no gap, but BOOTTIME proves the session was interrupted.
    assert evaluate(300_000_000, suspend_ns=5_000_000_000) is None
    assert evaluate(400_000_000, suspend_ns=5_000_000_000) == 105_600_000_000
    return
  if fault in changes:
    target, key, replacement = changes[fault]
    original = getattr(target, key)
    setattr(target, key, replacement)
  assert evaluate(200_000_000, stale=fault == 'stale') is None
  if fault in changes:
    setattr(target, key, original)
  assert evaluate(300_000_000) is None
  assert evaluate(400_000_000) == 100_600_000_000


def test_transport_sends_only_remaining_boottime_lease(monkeypatch):
  deadline = 110_180_000_000
  wire = encode_snapshot({'version': 1, 'sent': 100., 'parked_screen_off_ns': deadline, 'events': {}})
  monkeypatch.setattr(pv5_charge_display, 'charge_source_now_ns', lambda: 110_050_000_000)
  assert json.loads(age_warning_packet(wire, 100.03))['parked_screen_off_ns'] == 130_000_000
  assert 'parked_screen_off_ns' not in json.loads(age_warning_packet(wire, 99.99))
  monkeypatch.setattr(pv5_charge_display, 'charge_source_now_ns', lambda: deadline)
  assert 'parked_screen_off_ns' not in json.loads(age_warning_packet(wire, 100.03))


@pytest.mark.parametrize('field, elapsed, gear, status, size, expected', (
  (190_000_000, .1, 'P', 0, 0, None), (190_000_000, .1, 'P', 2, 3, 100),
  (190_000_000, .1, 'P', 0, 1, 33), (190_000_000, .1, 'D', 0, 0, 33),
  (190_000_000, .2, 'P', 0, 0, 33), (190_000_000, -.1, 'P', 0, 0, 33),
  (True, .01, 'P', 0, 0, 33), (251_000_000, .1, 'P', 0, 0, 33), (None, .1, 'P', 0, 0, 33),
))
def test_hud_blanks_hardware_backlight_only_while_fresh_and_parked(monkeypatch, field, elapsed, gear, status, size, expected):
  import hud_protocol
  from openpilot.common.pv5_lane_departure_alert import OEM_LDW_BSD_CRITICAL_ALERT

  # The control hook runs before rendering and needs no native raylib context.
  tree = ast.parse(Path(__file__).with_name('hud_health.py').read_text(encoding='utf8'))
  method = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == 'usb_brightness_setting')
  scope = dict(time=time, OEM_LDW_BSD_CRITICAL_ALERT=OEM_LDW_BSD_CRITICAL_ALERT,
               PARKED_FRESH_NS=pv5_parked_dashcam.FRESH_NS)
  exec(compile(ast.Module(body=[method], type_ignores=[]), '<HUD brightness>', 'exec'), scope)
  monkeypatch.setattr(time, 'monotonic', lambda: 50. + elapsed)
  monkeypatch.setattr(hud_protocol, 'read_snapshot', lambda: (50., {'parked_screen_off_ns': field}))
  state = NS(pv5_hud_gear=gear, alert=NS(status=status, size=size), onroad=True)
  assert scope['usb_brightness_setting'](NS(), state, 33) == expected
