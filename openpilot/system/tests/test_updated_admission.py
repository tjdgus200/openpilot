"""Check the actual offroad updater gate without starting processes or modifying settings."""
import ast
from itertools import product
from pathlib import Path
from types import SimpleNamespace

import pytest


def updater_gate():
  path = Path(__file__).parents[1] / "manager" / "process_config.py"
  tree = ast.parse(path.read_text(encoding="utf8"))
  fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "enable_updated")
  entry = next(n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
               and n.func.id == "PythonProcess" and n.args[0].value == "updated")
  assert entry.args[2].id == fn.name
  ns = {"Params": object, "car": SimpleNamespace(CarParams=object)}
  exec(compile(ast.Module(body=[fn], type_ignores=[]), str(path), "exec"), ns)
  return ns[fn.name]


@pytest.mark.parametrize("started,menu,disabled", list(product([False, True], repeat=3)))
def test_updater_respects_offroad_menu_and_disable_flag(started, menu, disabled):
  settings = {"SoftwareMenu": menu, "DisableUpdates": disabled}
  reads = []

  def get_bool(key):
    reads.append(key)
    return settings[key]

  gate = updater_gate()
  params = SimpleNamespace(get_bool=get_bool)
  assert gate(started, params, None) == (not started and menu and not disabled)
  assert reads == ([] if started else ["SoftwareMenu", "DisableUpdates"] if menu else ["SoftwareMenu"])
  settings["DisableUpdates"] = not disabled
  assert gate(started, params, None) == (not started and menu and disabled)
