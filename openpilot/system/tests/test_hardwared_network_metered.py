"""Exercise the real hardware poll loop with fake hardware and Params."""
import ast
from pathlib import Path
import queue
from types import SimpleNamespace

import pytest


@pytest.mark.parametrize(
  ("initial", "events", "expected", "errors"),
  [
    (None, [(False, None), (False, None), (True, None), (True, None)], [False, True], 0),
    (False, [(False, None), (False, "restore"), (False, None)], [False], 0),
    (None, [(True, "drop"), (True, None), (True, None)], [True, True], 0),
    (None, [(True, "write"), (True, None)], [True, True], 1),
    (None, [(True, "read"), (True, None)], [True], 1),
    (None, [(True, "init"), (True, None)], [True], 1),
  ],
)
def test_network_metered_rechecks_storage_without_blocking_device_state(initial, events, expected, errors):
  path = Path(__file__).parents[1] / "hardware" / "hardwared.py"
  tree = ast.parse(path.read_text(encoding="utf-8"))
  fn = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "hw_state_thread")
  writes = []
  published = []
  failures = []
  storage = initial
  fault = None
  metered = False
  frame = 0
  current_poll = 0
  period = 20  # The worker polls every 10 s at DT_HW = 0.5 s.

  def sample_network_type():
    nonlocal metered, fault, storage, current_poll
    metered, fault = events[current_poll]
    current_poll += 1
    if fault == "restore":
      storage = not metered
    return "wifi"

  class Params:
    def __init__(self):
      if fault == "init":
        raise OSError("param store unavailable")

    def get(self, key):
      assert key == "NetworkMetered"
      assert len(published) == current_poll  # Publish to the state queue before disk I/O.
      if fault == "read":
        raise OSError("read failed")
      return storage

    def put_bool(self, key, value):
      nonlocal storage
      assert key == "NetworkMetered"
      writes.append(value)
      if fault == "write":
        raise OSError("write failed")
      if fault != "drop":
        storage = value

  def tick(duration):
    nonlocal frame
    assert duration == 0.5
    frame += 1

  ns = {
    "HARDWARE": SimpleNamespace(
      get_network_type=sample_network_type, get_modem_temperatures=list,
      get_modem_data_usage=lambda: (0, 0), get_network_info=lambda: None,
      get_network_strength=lambda _: "great", get_network_metered=lambda _: metered,
    ),
    "DT_HW": 0.5, "AGNOS": False, "Params": Params, "queue": queue,
    "HardwareState": SimpleNamespace, "time": SimpleNamespace(sleep=tick),
    "cloudlog": SimpleNamespace(exception=failures.append),
  }
  exec(compile(ast.Module(body=[fn], type_ignores=[]), str(path), "exec"), ns)
  end = SimpleNamespace(is_set=lambda: frame >= len(events) * period)
  hw_queue = SimpleNamespace(put_nowait=lambda state: published.append(state.network_metered))
  ns["hw_state_thread"](end, hw_queue)

  assert writes == expected
  assert published == [event[0] for event in events]
  assert storage == events[-1][0]
  assert failures == ["Error saving NetworkMetered"] * errors
