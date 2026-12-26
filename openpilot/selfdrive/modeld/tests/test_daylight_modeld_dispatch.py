"""Exercise the real first-frame daylight settings poll without opening cameras."""
import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

from openpilot.selfdrive.modeld.cheddar_model import CheddarModelState
from openpilot.selfdrive.modeld.constants import ModelConstants
from openpilot.selfdrive.modeld.internal_daylight import daylight75_crops


@pytest.fixture
def daylight_poll():
  source = Path(__file__).parents[1] / 'modeld.py'
  tree = ast.parse(source.read_text(encoding='utf-8'))
  main = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'main')
  poll = next(node for node in ast.walk(main) if isinstance(node, ast.If)
              and 'frame % ModelConstants.MODEL_RUN_FREQ == 1' in ast.unparse(node.test))
  code = compile(ast.Module(body=[poll], type_ignores=[]), str(source), 'exec')

  def run(small_model, model, enabled, frame=1, pv5=False):
    settings = {'ModelRoadDaylight75': enabled[0], 'ModelWideRoadDaylight75': enabled[1]}
    exec(code, dict(frame=frame, pv5_lane_source=pv5, ModelConstants=ModelConstants, daylight75_crops=daylight75_crops,
                    params=SimpleNamespace(get_bool=settings.__getitem__), main_wide_camera=False,
                    use_extra_client=True, small_model=small_model, model=model))

  return run


@pytest.mark.parametrize('key', ['scarab', 'k-model'])
@pytest.mark.parametrize('crops', [(False, False), (True, False), (False, True), (True, True)])
@pytest.mark.parametrize('wrapped', [False, True])
def test_isolated_internal_models_allow_first_frame_daylight_poll(daylight_poll, key, crops, wrapped):
  # Use the worker owner's actual interface without starting QCOM or its child.
  small = CheddarModelState.__new__(CheddarModelState)
  small.pv5_internal_id = key
  small.process = None
  calls = []
  active = SimpleNamespace(update_daylight75=calls.append) if wrapped else small

  daylight_poll(small, active, crops)
  daylight_poll(small, active, (not crops[0], not crops[1]), frame=2)

  assert calls == ([crops] if wrapped else [])


@pytest.mark.parametrize('backend', ['CD210', 'Vega', 'Crumbly'])
@pytest.mark.parametrize('wrapped', [False, True])
def test_supported_crop_updates_are_preserved(daylight_poll, backend, wrapped):
  internal, external = [], []
  # CD210 and Vega use the inherited InternalDaylight75 object. Crumbly
  # sends crop flags through its worker API. The Jetlink wrapper has its own.
  if backend == 'Crumbly':
    small = SimpleNamespace(update_daylight75=internal.append)
  else:
    small = SimpleNamespace(internal_daylight=SimpleNamespace(set_crops=internal.append))
  active = SimpleNamespace(update_daylight75=external.append) if wrapped else small

  daylight_poll(small, active, (True, False))
  daylight_poll(small, active, (False, False))
  assert internal == [(True, False), (False, False)]
  assert external == (internal if wrapped else [])


@pytest.mark.parametrize('frame', [1, 2, 21, 41, 101])
@pytest.mark.parametrize('wrapped', [False, True])
def test_pv5_does_not_dispatch_saved_brightness_settings(daylight_poll, frame, wrapped):
  calls = []
  small = SimpleNamespace(internal_daylight=SimpleNamespace(set_crops=calls.append))
  active = SimpleNamespace(update_daylight75=calls.append) if wrapped else small
  daylight_poll(small, active, (True, True), frame=frame, pv5=True)
  assert not calls
