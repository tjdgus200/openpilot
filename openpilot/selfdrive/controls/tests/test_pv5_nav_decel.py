"""Exercise the Carrot camera target and planner speed handoff without native IPC."""
import ast
import math
import os
from pathlib import Path
import time
from types import SimpleNamespace
import unittest


def _production_methods(relative_path, names, **namespace):
  source = REPO / relative_path
  tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
  methods = [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name in names]
  if len(methods) != len(names):
    raise AssertionError(f"Could not find unique production methods in {source}")
  exec(compile(ast.Module(body=methods, type_ignores=[]), str(source), "exec"), namespace)
  return tuple(namespace[name] for name in names)


REPO = Path(os.environ.get("PV5_NAV_TEST_ROOT", Path(__file__).resolve().parents[4]))
CARROT = Path("openpilot/selfdrive/carrot")
_update_sdi, _calculate_current_speed = _production_methods(
  CARROT / "pv5_carrot_serv.py", ("_update_sdi", "calculate_current_speed"), math=math,
)
input_path = REPO / CARROT / "carrot_man_input.py"
input_namespace = {}
exec(compile(input_path.read_text(encoding="utf-8"), str(input_path), "exec"), input_namespace)
_update_carrot_man, = _production_methods(
  CARROT / "carrot_functions.py", ("_update_carrot_man",), get_carrot_man=input_namespace["get_carrot_man"],
)


class CameraSpeedCapTest(unittest.TestCase):
  def test_camera_ramp_and_fresh_cruise_cap(self):
    service = SimpleNamespace(nSdiType=0, nSdiSpeedLimit=60, nSdiDist=100, nSdiBlockType=0,
                              nSdiPlusType=-1, autoNaviSpeedCtrlMode=2, autoNaviSpeedSafetyFactor=1.05)
    _update_sdi(service)
    self.assertEqual(service.xSpdLimit, 63)
    target = _calculate_current_speed(service, service.xSpdDist, service.xSpdLimit, 7, 1.2)
    self.assertEqual(target, 63)
    self.assertGreater(_calculate_current_speed(service, 200, service.xSpdLimit, 7, 1.2), target)

    class SubMaster(dict):
      pass

    sm = SubMaster(carState=SimpleNamespace(leftBlinker=False),
                   carrotMan=SimpleNamespace(desiredSpeed=int(target), trafficState=0,
                                             atcType="none", activeCarrot=3, xDistToTurn=0))
    sm.seen = sm.alive = sm.valid = {"carrotMan": True}
    sm.recv_time = {"carrotMan": time.monotonic()}
    planner = SimpleNamespace(signal_detection_suspended=False, trafficState_carrot=0)
    self.assertEqual(_update_carrot_man(planner, sm, 90, 95), (63, False))
    self.assertEqual(_update_carrot_man(planner, sm, 55, 55), (55, False))
    sm.recv_time["carrotMan"] -= 2
    self.assertEqual(_update_carrot_man(planner, sm, 90, 95), (95, False))

  def test_fixed_and_mobile_camera_mode(self):
    service = SimpleNamespace(nSdiSpeedLimit=60, nSdiDist=100, nSdiBlockType=0,
                              nSdiPlusType=-1, autoNaviSpeedSafetyFactor=1.05)
    for camera_type, mode, expected in ((0, 0, 0), (0, 2, 63), (7, 2, 0), (7, 3, 63)):
      with self.subTest(camera_type=camera_type, mode=mode):
        service.nSdiType = camera_type
        service.autoNaviSpeedCtrlMode = mode
        _update_sdi(service)
        self.assertEqual(service.xSpdLimit, expected)


if __name__ == "__main__":
  unittest.main()
