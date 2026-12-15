"""The legacy PV5 lane-edge switch must remain inert, including on upgrades."""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def test_retired_lane_boundary_has_no_control_hook():
  controls = ROOT / "selfdrive" / "controls"
  assert not (controls / "lib" / "pv5_lane_boundary.py").exists()
  source = (controls / "controlsd.py").read_text(encoding="utf-8")
  for marker in ("Pv5LaneBoundary", "pv5_lane_boundary", "pv5_lane_center", "pv5LaneCenter"):
    assert marker not in source


def test_retired_lane_boundary_is_not_configurable():
  settings = json.loads((ROOT / "selfdrive" / "carrot_settings.json").read_text(encoding="utf-8"))
  assert "Pv5LaneBoundaryAssist" not in json.dumps(settings)
  assert "Pv5LaneBoundaryAssist" not in (ROOT / "common" / "params_keys.h").read_text(encoding="utf-8")
