"""Cross-version Carrot status over the existing display snapshot."""
from pathlib import Path
import sys
from types import SimpleNamespace as NS
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hud_protocol as hud


class Input(dict):
  pass


@pytest.fixture
def builder():
  sm = Input(carParams=NS(carFingerprint='KIA_PV5', notCar=False),
             carState=NS(parallaxAutoState=1, brakeHoldActive=False, softHoldActive=False, carrotCruise=1),
             carControl=NS(latActive=True, actuators=NS(parallaxActive=True)),
             controlsState=NS(parallaxSteeringActive=True))
  sm.alive = dict.fromkeys(sm, True)
  sm.valid = dict.fromkeys(sm, True)
  sm.recv_time = dict.fromkeys(sm, 9.95)
  sm.logMonoTime = dict.fromkeys(sm, 9_930_000_000)
  b = object.__new__(hud.SnapshotBuilder)
  b.sm = sm
  return b


def wire(b):
  return b.carrot_status(10., 10_000_000_000)


def snapshot(b, code):
  return 20., dict(sent=10., received=b.sm.recv_time, mono=b.sm.logMonoTime, valid=b.sm.valid, alive=b.sm.alive,
                   events=dict.fromkeys(b.sm, 'event'), pv5_carrot=code)


def test_applied_and_released(builder):
  b = builder
  assert wire(b) == 3
  b.sm['controlsState'].parallaxSteeringActive = False
  assert wire(b) == 2
  b.sm['carControl'].actuators.parallaxActive = False
  assert wire(b) == 1
  b.sm['carState'].brakeHoldActive = True
  assert wire(b) == 0


@pytest.mark.parametrize('section, expected', [(3, 3), (6, 1), (7, 2), (8, 2), (0, 2), (2, 0)])
def test_cruise_states(builder, section, expected):
  builder.sm['carState'].parallaxAutoState = section
  assert wire(builder) == expected


@pytest.mark.parametrize('service', ['carControl', 'controlsState', 'carState'])
@pytest.mark.parametrize('field,value', [('valid',False), ('alive',False), ('recv_time',9.69), ('logMonoTime',9_690_000_000),
                                         ('recv_time',10.01), ('logMonoTime',10_000_000_001)])
def test_faults_cancel_plus(builder, service, field, value):
  getattr(builder.sm, field)[service] = value
  assert wire(builder) != 3
  assert hud.carrot_display_status(snapshot(builder, 3), 20.01) != 3


@pytest.mark.parametrize('code', [None, '3', True, 3.0, -1, 4, [], {}])
def test_invalid_packet(builder, code):
  assert hud.carrot_display_status(snapshot(builder, code), 20.01) == 0


def test_no_previous_label_on_loss(builder):
  snap = snapshot(builder, wire(builder))
  assert hud.carrot_display_status(snap, 20.1) == 3
  assert hud.carrot_display_status(snap, 20.25) == 0
  assert hud.carrot_display_status(snap, 19.99) == 0
  assert hud.carrot_display_status(None, 20.) == 0
  del snap[1]['events']['carControl']
  assert hud.carrot_display_status(snap, 20.1) != 3
  del snap[1]['pv5_carrot']
  assert hud.carrot_display_status(snap, 20.1) == 0


def test_other_car_and_simulation(builder):
  builder.sm['carParams'].notCar = True
  assert wire(builder) == 0
  builder.sm['carParams'].notCar = False
  builder.sm['carParams'].carFingerprint = 'KIA_EV6'
  assert wire(builder) == 0
