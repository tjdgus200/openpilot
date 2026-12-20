from binascii import crc_hqx
from unittest.mock import Mock

import pytest

from opendbc.car import Bus, structs
from opendbc.car.hyundai import pv5_carstate as carstate, hyundaicanfd
from opendbc.car.hyundai.interface import CarInterface
from opendbc.car.hyundai.values import CAR, HyundaiFlags


ADDRESS = 0x357
NOW = 10_000_000_000


def voltage_frame(mv=13876, *, bus=0, length=32, good_crc=True):
  data = bytearray(length)
  data[16:18] = mv.to_bytes(2, 'little')
  crc = crc_hqx(data[2:] + ADDRESS.to_bytes(2, 'little'), 0) ^ {24: 0x819D, 32: 0x9F5B}[length]
  data[:2] = (crc ^ (not good_crc)).to_bytes(2, 'little')
  return ADDRESS, bytes(data), bus


def interface(monkeypatch, *, candidate=CAR.KIA_PV5, not_car=False, hda2=False):
  params = Mock()
  params.get_int.return_value = 0
  params.get_bool.return_value = False
  params.get.return_value = '{0: {}, 1: {}, 2: {}}'
  monkeypatch.setattr(carstate, 'Params', lambda: params)
  monkeypatch.setattr(hyundaicanfd, 'Params', lambda: params)
  flags = HyundaiFlags.CANFD | HyundaiFlags.EV | HyundaiFlags.CANFD_CAMERA_SCC | HyundaiFlags.CANFD_ALT_BUTTONS
  if hda2:
    flags |= HyundaiFlags.CANFD_HDA2
  cp = structs.CarParams(carFingerprint=candidate, brand='hyundai', notCar=not_car, flags=int(flags), safetyConfigs=[{}])
  ci = CarInterface.__new__(CarInterface)
  ci.CP = cp
  ci.CS = carstate.CarState(cp)
  ci.can_parsers = ci.CS.get_can_parsers(cp)
  ci.v_ego_cluster_seen = False
  return ci


def sample(ci, stamp, *frames):
  ret = ci.update([(stamp, list(frames))])
  return ret.pv5VehicleVoltageMv, ret.pv5VehicleVoltageMonoTime


@pytest.mark.parametrize('hda2, source', [(False, Bus.pt), (True, Bus.alt)])
def test_only_bus_zero_original_is_published(monkeypatch, hda2, source):
  ci = interface(monkeypatch, hda2=hda2)
  parser = ci.can_parsers[source]
  assert parser.bus == 0 and parser.message_states[ADDRESS].ignore_alive
  assert sample(ci, NOW, voltage_frame(bus=2)) == (0, 0)
  assert sample(ci, NOW + 1, voltage_frame()) == (13876, NOW + 1)
  assert sample(ci, NOW + 2, voltage_frame(mv=12650, bus=2)) == (13876, NOW + 1)
  assert sample(ci, NOW + 3, voltage_frame(mv=14610)) == (14610, NOW + 3)
  with structs.CarState.from_bytes(ci.update([(NOW + 4, [])]).to_bytes()) as decoded:
    assert (decoded.pv5VehicleVoltageMv, decoded.pv5VehicleVoltageMonoTime) == (14610, NOW + 3)


@pytest.mark.parametrize('bad_frame', [voltage_frame(good_crc=False), voltage_frame(length=24),
                                       voltage_frame(mv=0), voltage_frame(mv=0xFFFF)])
def test_bad_source_revokes_prior_measurement(monkeypatch, bad_frame):
  ci = interface(monkeypatch)
  assert sample(ci, NOW, voltage_frame()) == (13876, NOW)
  assert sample(ci, NOW + 1, bad_frame) == (0, 0)
  assert sample(ci, NOW + 2) == (0, 0)
  assert sample(ci, NOW + 3, voltage_frame(mv=12120)) == (12120, NOW + 3)


@pytest.mark.parametrize('candidate, not_car', [(CAR.KIA_EV6, False), (CAR.KIA_PV5, True)])
def test_other_cars_never_register_voltage_signal(monkeypatch, candidate, not_car):
  ci = interface(monkeypatch, candidate=candidate, not_car=not_car)
  assert all(ADDRESS not in parser.message_states for parser in ci.can_parsers.values())


def test_vehicle_voltage_schema_keeps_legacy_navigation_fields():
  fields = structs.CarState.schema.fields
  assert fields['vehicleNaviTurnInfo'].proto.ordinal.explicit == 128
  assert fields['vehicleNaviTurnDistance'].proto.ordinal.explicit == 129
  assert fields['vehicleNaviTurnValid'].proto.ordinal.explicit == 133
  assert fields['pv5VehicleVoltageMv'].proto.ordinal.explicit == 134
  assert fields['pv5VehicleVoltageMonoTime'].proto.ordinal.explicit == 135
  legacy = structs.CarState(vehicleNaviTurnInfo=3, vehicleNaviTurnDistance=420.0, vehicleNaviTurnValid=True)
  with structs.CarState.from_bytes(legacy.to_bytes()) as decoded:
    assert (decoded.vehicleNaviTurnInfo, decoded.vehicleNaviTurnDistance, decoded.vehicleNaviTurnValid) == (3, 420.0, True)
    assert (decoded.pv5VehicleVoltageMv, decoded.pv5VehicleVoltageMonoTime) == (0, 0)
