"""Guard removal of the PV5 FOV preview from both onroad UIs."""
import ast
from pathlib import Path

import pytest


UI = Path(__file__).parents[1]


@pytest.mark.parametrize("view", ["onroad/augmented_road_view.py", "mici/onroad/augmented_road_view.py"])
def test_onroad_view_uses_the_standard_camera_path(view):
  tree = ast.parse((UI / view).read_text(encoding="utf-8"))
  renderer = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "AugmentedRoadView")
  assert not any(isinstance(node, ast.Attribute) and node.attr == "_fov_preview" for node in ast.walk(renderer))
  methods = {node.name for node in renderer.body if isinstance(node, ast.FunctionDef)}
  assert {"_update_calibration", "_calc_frame_matrix"} <= methods
  assert "_draw_frame_overlay" not in methods
