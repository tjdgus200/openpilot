"""PV5 camera height must affect only the published lane/edge geometry."""
import ast
import json
from pathlib import Path
from types import SimpleNamespace as NS

import numpy as np
import pytest

from openpilot.cereal import log
from openpilot.common.big_model_catalog import catalog
from openpilot.selfdrive.modeld.constants import ModelConstants, Plan
from openpilot.selfdrive.modeld.fill_model_msg import PublishState, fill_model_msg
from openpilot.selfdrive.modeld.parse_model_outputs import Parser

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize('name', tuple(catalog()))
def test_published_geometry_and_unmodified_model_outputs(name):
  spec = json.loads((ROOT / 'model_catalog' / catalog()[name]['jetson_spec']).read_text())
  raw = {key: np.zeros((1, stop-start), np.float32) for key, (start, stop) in spec['output_slices'].items()}
  outputs = Parser().parse_outputs(raw)
  x = np.asarray(ModelConstants.X_IDXS)
  outputs['plan'][0, :, Plan.POSITION] = np.column_stack((x, x*.01, x*.003))
  for key, intercepts in (('lane_lines', [-4., -1.3, 1.4, 4.]), ('road_edges', [-6., 7.])):
    outputs[key][0, :, :, 0] = np.asarray(intercepts)[:, None] + .002*x**2
    outputs[key][0, :, :, 1] = 1.34 + .002*x
  original = {k: outputs[k].copy() for k in ('lane_lines', 'road_edges', 'plan')}
  action = log.ModelDataV2.Action.new_message(desiredCurvature=-.002, desiredAcceleration=.1)

  def publish(valid=True, **kwargs):
    event = log.Event.new_message()
    event.init('modelV2')
    fill_model_msg(event, outputs, action, PublishState(), 5, 5, 5, 0., 1, .02, valid, **kwargs)
    with log.Event.from_bytes(event.to_bytes()) as decoded:
      return decoded.modelV2.to_dict()

  plain = publish()
  assert plain == publish(pv5_lane_height=False) == publish(False, pv5_lane_height=True)
  scaled = publish(pv5_lane_height=True)
  k = 1.68 / float(original['lane_lines'][0, 1, 0, 1])
  for field, key in (('laneLines', 'lane_lines'), ('roadEdges', 'road_edges')):
    for idx, (before, after) in enumerate(zip(plain[field], scaled[field], strict=True)):
      for i, axis in enumerate(('y', 'z')):
        src = original[key][0, idx, :, i]
        np.testing.assert_array_equal(before[axis], src)
        np.testing.assert_allclose(after.pop(axis), k*np.interp(x/k, x, src), atol=2e-5, rtol=1e-6)
        before.pop(axis)
  assert not plain['meta'].pop('pv5LaneHeightApplied')
  assert scaled['meta'].pop('pv5LaneHeightApplied')
  assert plain == scaled
  for key, value in original.items():
    np.testing.assert_array_equal(outputs[key], value)
  outputs['lane_lines'][0, 1, 0, 1] = .5
  assert publish(pv5_lane_height=True) == publish()


def test_real_pv5_only_startup_gate_and_wiring():
  path = ROOT / 'modeld.py'
  tree = ast.parse(path.read_text(encoding='utf-8'))
  main = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'main')
  body = [n for n in main.body if isinstance(n, ast.Assign)
          and ast.unparse(n.targets[0]) in ('pv5_lane_source', 'pv5_lane_height')]
  assert len(body) == 2
  gate = compile(ast.Module(body=body, type_ignores=[]), str(path), 'exec')
  for case in ('off', 'on', 'other', 'notCar', 'demo', 'sim', 'brand'):
    reads = []
    cp = NS(carFingerprint='OTHER' if case == 'other' else 'KIA_PV5',
            notCar=case == 'notCar', brand='other' if case == 'brand' else 'hyundai')
    ns = dict(CP=cp, demo=case == 'demo', SIMULATION=case == 'sim',
              params=NS(get_bool=lambda key: reads.append(key) or case != 'off'))
    exec(gate, ns)
    assert ns['pv5_lane_height'] == (case == 'on')
    assert reads == (['Pv5LaneHeightCorrection'] if case in ('off', 'on') else [])
  calls = [n for n in ast.walk(main) if isinstance(n, ast.Call)]
  fill, = [n for n in calls if ast.unparse(n.func) == 'fill_model_msg']
  assert any(k.arg == 'pv5_lane_height' and ast.unparse(k.value) == 'pv5_lane_height' for k in fill.keywords)
  assert fill.lineno < next(n.lineno for n in calls if ast.unparse(n.func) == 'DH.update')
