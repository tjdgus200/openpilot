from datetime import datetime, timedelta
from unittest.mock import Mock

import pytest

from opendbc.car import structs
from opendbc.car.hyundai import carstate, pv5_carstate
from opendbc.car.hyundai.interface import CarInterface
from opendbc.car.hyundai.values import CAR, HyundaiFlags
from opendbc.car.interfaces import CarInterfaceBase


@pytest.mark.parametrize("candidate,not_car,has_local_time,warm", [
  (CAR.KIA_PV5, False, True, True),
  (CAR.KIA_PV5, False, False, False),
  (CAR.KIA_PV5, True, True, False),
  (CAR.KIA_EV6, False, True, False),
])
def test_local_time_prewarms_only_in_selected_pv5_carstate(monkeypatch, candidate, not_car, has_local_time, warm):
  params = Mock()
  params.get_int.return_value = 0
  params.get_bool.return_value = False
  bus = {1264: 8} if has_local_time else {}
  params.get.return_value = repr({0: bus, 1: bus, 2: bus})

  def init_selected_state(self, cp):
    self.CS = self.CarState(cp)

  monkeypatch.setattr(CarInterfaceBase, "__init__", init_selected_state)
  monkeypatch.setattr(pv5_carstate, "Params", lambda: params)
  monkeypatch.setattr(carstate, "Params", lambda: params)
  convert = Mock()
  clock = Mock(return_value=convert)
  monkeypatch.setattr(pv5_carstate, "datetime", clock)
  cp = structs.CarParams(carFingerprint=candidate, brand="hyundai", notCar=not_car,
                        flags=int(HyundaiFlags.CANFD | HyundaiFlags.EV | HyundaiFlags.CANFD_CAMERA_SCC),
                        safetyConfigs=[{}])

  interface = CarInterface(cp)
  expected_type = pv5_carstate.CarState if candidate == CAR.KIA_PV5 and not not_car else carstate.CarState
  assert type(interface.CS) is expected_type
  assert interface.CS.LOCAL_TIME == has_local_time
  assert interface.CS.time_zone == "UTC"
  assert clock.call_count == convert.timestamp.call_count == int(warm)
  if warm:
    assert datetime(*clock.call_args.args, **clock.call_args.kwargs).utcoffset() == timedelta(hours=1)
