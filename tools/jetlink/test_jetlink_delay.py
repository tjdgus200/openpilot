"""PC coverage of the lateral and longitudinal action times in Jetlink staging."""

import numpy as np
import pytest

from jetlink.spec import ModelSpec
from openpilot.common import big_model_catalog as catalog
from openpilot.selfdrive.modeld.jetlink.inputs import fill_inputs


@pytest.mark.parametrize('model_key', tuple(catalog.available()))
def test_lateral_action_time_changes_only_its_jetlink_input(model_key):
  spec = ModelSpec.from_dict(catalog.model_spec(model_key))
  desire = np.zeros(spec.packed_shapes['desire'], np.float32)
  desire[1] = 1
  inputs = {'desire_pulse': desire, 'traffic_convention': np.array([1, 0], np.float32)}
  if 'nav_map' in spec.packed_shapes:
    inputs['nav_map'] = np.full(spec.packed_shapes['nav_map'], 80, np.float32)
  if 'navigation' in spec.packed_shapes:
    inputs['navigation'] = np.linspace(0, 1, 47, dtype=np.float32)

  def stage(action_times):
    packed = np.full(spec.packed_nelem, -1, np.float32)
    arrays = np.split(packed, np.cumsum(spec.packed_sizes)[:-1])
    views = {name: array.reshape(shape) for (name, shape), array in zip(spec.packed_shapes.items(), arrays, strict=True)}
    previous_desire = np.zeros_like(desire)
    fill_inputs(views, {**inputs, 'action_t': action_times}, previous_desire)
    np.testing.assert_array_equal(previous_desire, desire)
    return views

  baseline_times = np.array([.505, .42], np.float32)
  adjusted_times = np.array([.635, .42], np.float32)
  baseline = stage(baseline_times)
  adjusted = stage(adjusted_times)

  np.testing.assert_array_equal(baseline['action_t'].ravel(), baseline_times)
  np.testing.assert_array_equal(adjusted['action_t'].ravel(), adjusted_times)
  assert baseline['action_t'].ravel()[1] == adjusted['action_t'].ravel()[1]
  for name in spec.packed_shapes.keys() - {'action_t'}:
    np.testing.assert_array_equal(baseline[name], adjusted[name], err_msg=name)
