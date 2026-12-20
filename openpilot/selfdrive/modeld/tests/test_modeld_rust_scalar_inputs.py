from types import SimpleNamespace

import numpy as np
import pytest

from openpilot.selfdrive.modeld.jetlink.inputs import traffic_convention_dtype
from jetlink import pv5_fast


def test_pv5_traffic_convention_uses_native_scalar_staging():
  if pv5_fast._scalars is None:
    pytest.skip('PV5 Rust scalar kernel is not enabled in this environment')

  cp = SimpleNamespace(brand='hyundai', carFingerprint='KIA_PV5', notCar=False)
  model = SimpleNamespace(client=None)
  traffic_dtype = traffic_convention_dtype(cp, model, demo=False, simulation=False)
  assert traffic_dtype == np.dtype(np.float32)

  views = {name: np.zeros(shape, np.float32) for name, shape in
           {'desire': (8,), 'traffic_convention': (1, 2), 'action_t': (1, 2)}.items()}
  inputs = {'desire_pulse': np.zeros(8, np.float32),
            'traffic_convention': np.array([1., 0.], dtype=traffic_dtype),
            'action_t': np.array([.3, .4], np.float32)}
  previous_desire = np.zeros(8, np.float32)

  assert pv5_fast.stage_scalars(views, inputs, previous_desire)
  np.testing.assert_array_equal(views['traffic_convention'], [[1., 0.]])


def test_non_pv5_or_non_jetlink_keeps_legacy_traffic_dtype(monkeypatch):
  pv5 = SimpleNamespace(brand='hyundai', carFingerprint='KIA_PV5', notCar=False)
  other_car = SimpleNamespace(brand='hyundai', carFingerprint='OTHER', notCar=False)
  model = SimpleNamespace(client=None)
  assert traffic_convention_dtype(pv5, object(), demo=False, simulation=False) == np.dtype(np.float64)
  assert traffic_convention_dtype(other_car, model, demo=False, simulation=False) == np.dtype(np.float64)
  monkeypatch.setattr(pv5_fast, '_scalars', None)
  adapter = SimpleNamespace(client=None)
  assert traffic_convention_dtype(pv5, adapter, demo=False, simulation=False) == np.dtype(np.float64)
  assert traffic_convention_dtype(pv5, adapter, demo=True, simulation=False) == np.dtype(np.float64)
  assert traffic_convention_dtype(pv5, adapter, demo=False, simulation=True) == np.dtype(np.float64)
