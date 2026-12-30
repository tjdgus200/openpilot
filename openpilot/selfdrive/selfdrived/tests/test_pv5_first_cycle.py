"""Run the production startup blocks without opening carState or CAN sockets."""
import ast
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from openpilot.cereal import car


SELFDRIVE = Path(__file__).resolve().parents[2]


def method(path, name):
  tree = ast.parse((SELFDRIVE / path).read_text(encoding="utf-8"))
  return next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == name).body


def position(body, target):
  return next(i for i, n in enumerate(body) if isinstance(n, ast.Assign) and ast.unparse(n.targets[0]) == target)


def run(nodes, **namespace):
  exec(compile(ast.Module(body=nodes, type_ignores=[]), "<startup>", "exec"), namespace)


@pytest.mark.parametrize("brand,model,not_car,expected", [
  ("hyundai", "KIA_PV5", False, 1),
  ("hyundai", "KIA_PV5", True, 0),
  ("hyundai", "KIA_EV6", False, 0),
  ("mock", "KIA_PV5", False, 0),
])
def test_pv5_prepares_dependencies_before_subscribing_and_applying(brand, model, not_car, expected):
  state = NS(CP=NS(brand=brand, carFingerprint=model, notCar=not_car))
  body = method("selfdrived/selfdrived.py", "__init__")
  first = position(body, "self.excessive_actuation") + 1
  end = position(body, "self.pm")
  assert end < position(body, "self.car_state_sock")
  probe = Mock()
  load = Mock(return_value=NS(fault_active=probe))
  run(body[first:end], self=state, __builtins__={"__import__": load})
  assert load.call_count == expected
  if expected:
    assert load.call_args.args[0] == "openpilot.selfdrive.modeld.jetlink.link"
  probe.assert_not_called()  # Do not snapshot the flag at boot.


@pytest.mark.parametrize("brand,model,not_car,expected", [
  ("hyundai", "KIA_PV5", False, 1),
  ("hyundai", "KIA_PV5", True, 0),
  ("hyundai", "KIA_EV6", False, 0),
  ("mock", "KIA_PV5", False, 0),
])
def test_pv5_only_copies_scratch_actuators(brand, model, not_car, expected):
  state = NS(CP=NS(brand=brand, carFingerprint=model, notCar=not_car))
  body = method("car/card.py", "__init__")
  end = position(body, "self.CP.alternativeExperience")
  first = next(i for i, node in enumerate(body) if isinstance(node, ast.If) and ast.unparse(node.test) == "CI is None") + 1
  copies = []

  def scratch():
    reader = car.CarControl.Actuators.new_message().as_reader()
    return NS(as_reader=lambda: NS(as_builder=lambda: copies.append(reader.as_builder())))

  run(body[first:end], self=state, car=NS(CarControl=NS(Actuators=NS(new_message=scratch))))
  assert len(copies) == expected
  assert vars(state).keys() == {"CP"}


def test_fault_is_checked_live_on_every_event_update(monkeypatch, tmp_path):
  from openpilot.selfdrive.modeld.jetlink import link
  stamp = tmp_path / "fault"
  monkeypatch.setattr(link, "FAULT", stamp)
  monkeypatch.setattr(link, "time", NS(monotonic=lambda: 100.))
  body = method("selfdrived/selfdrived.py", "update_events")
  end = next(i for i, node in enumerate(body) if isinstance(node, ast.If) and 'self.sm[' in ast.unparse(node.test))
  state = NS(CP=NS(brand="hyundai", carFingerprint="KIA_PV5", notCar=False), events=set())
  for when, expected in ((None, False), ("99", True), ("95", False), ("101", False), ("bad", False), ("100", True)):
    if when is not None:
      stamp.write_text(when)
    run(body[:end], self=state, EventName=NS(commIssue=1))
    assert state.events == ({1} if expected else set())
