"""Exercise hardwared's production engagement block with a virtual Params disk."""
import ast
import io
from pathlib import Path
from types import SimpleNamespace
from typing import Optional
import unittest


OPENPILOT = Path(__file__).resolve().parents[3]
HARDWARED = ast.parse((OPENPILOT / "system/hardware/hardwared.py").read_text(encoding="utf-8"))


def load_definition(tree, name, scope):
  node = next(node for node in tree.body if isinstance(node, (ast.ClassDef, ast.FunctionDef)) and node.name == name)
  exec(compile(ast.Module([node], []), "<production source>", "exec"), scope)


def engagement_code():
  thread = next(node for node in HARDWARED.body if isinstance(node, ast.FunctionDef) and node.name == "hardware_thread")
  loop = next(node for node in thread.body if isinstance(node, ast.While))
  start = next(i for i, node in enumerate(loop.body) if ast.unparse(node).startswith("should_start = "))
  end = next(i for i, node in enumerate(loop.body) if ast.unparse(node).startswith("tesla_no_sleep = "))
  return compile(ast.Module(loop.body[start:end], []), "<hardware_thread engagement>", "exec")


class Disk:
  def __init__(self, car_params=b"pv5"):
    self.car_params = car_params
    self.delay = 0.0
    self.now = 10.0
    self.calls = []
    self.pending = []
    self.saved = None

  def get(self, key):
    assert key == "CarParams"
    return self.car_params

  def put_bool(self, key, value):
    self.calls.append(("sync", key, value))
    self.now += self.delay
    self.saved = value

  def put_bool_nonblocking(self, key, value):
    self.calls.append(("queued", key, value))
    self.pending.append(value)

  def finish_writes(self):
    while self.pending:
      self.saved = self.pending.pop(0)


class Engagement:
  def __init__(self, car_params=b"pv5"):
    self.disk = Disk(car_params)
    self.kmsg = []
    scope = {
      "Params": Disk,
      "time": SimpleNamespace(monotonic=lambda: self.disk.now),
      "messaging": SimpleNamespace(log_from_bytes=lambda raw, schema: SimpleNamespace(
        brand="hyundai", carFingerprint="KIA_PV5" if raw in (b"pv5", b"notcar") else "KIA_OTHER",
        notCar=raw == b"notcar",
      )),
      "car": SimpleNamespace(CarParams=object()),

    }
    policy = ast.parse((OPENPILOT / "system/hardware/pv5_park_cpu.py").read_text(encoding="utf-8"))
    load_definition(policy, "is_pv5_carparams", scope)
    load_definition(HARDWARED, "_CarParamsCache", scope)
    self.stack = dict(params=self.disk, cp_cache=scope["_CarParamsCache"](refresh_s=0),
                      started_ts=None, should_start_prev=False, count=0, engaged_prev=False,
                      park_blocks_start=False, startup_conditions={"ready": True},
                      open=self.open_log)
    self.code = engagement_code()

  def open_log(self, path, mode):
    assert (path, mode) == ("/dev/kmsg", "w")
    self.kmsg.append(path)
    return io.StringIO()

  def tick(self, started, enabled):
    self.stack["onroad_conditions"] = {"started": started}
    self.stack["sm"] = State({"selfdriveState": SimpleNamespace(enabled=enabled)}, {"selfdriveState": enabled is not None})
    exec(self.code, self.stack)
    self.stack["should_start_prev"] = self.stack["should_start"]
    self.stack["started_ts"] = self.disk.now if started else None
    self.stack["count"] += 1


class State(dict):
  def __init__(self, data, updated):
    super().__init__(data)
    self.updated = updated


class TestPv5EngagementIO(unittest.TestCase):
  def test_ordered_pv5_resets_and_edges_when_carparams_disappears(self):
    app = Engagement()
    app.tick(True, True)  # Startup reset and first enable in one cycle.
    app.tick(True, True)  # Repeated samples do not write or log again.
    app.disk.car_params = None
    app.tick(False, False)  # Onroad-to-offroad reset queues behind earlier writes.
    self.assertEqual(app.disk.calls, [("queued", "IsEngaged", value) for value in (False, True, False)])
    self.assertEqual(len(app.kmsg), 2)
    app.disk.finish_writes()
    self.assertIs(app.disk.saved, False)

  def test_other_cars_keep_synchronous_order_and_logging(self):
    for car in (b"other", b"notcar", None):
      with self.subTest(car=car):
        app = Engagement(car)
        app.tick(True, True)
        app.tick(True, True)
        app.tick(True, False)
        self.assertEqual(app.disk.calls, [("sync", "IsEngaged", value) for value in (False, True, False)])
        self.assertEqual(len(app.kmsg), 3)

  def test_2_5_second_pv5_disk_delay_does_not_disrupt_frequency(self):
    scope = {"Optional": Optional}
    for path, class_name in (("common/utils.py", "MovingAverage"),
                             ("cereal/messaging/__init__.py", "FrequencyTracker")):
      load_definition(ast.parse((OPENPILOT / path).read_text(encoding="utf-8")), class_name, scope)
    manager_tree = ast.parse((OPENPILOT / "system/manager/manager.py").read_text(encoding="utf-8"))
    (guard,) = (node.value for node in ast.walk(manager_tree) if isinstance(node, ast.Assign)
                and any(isinstance(target, ast.Name) and target.id == "supervise_due" for target in node.targets))
    manager_due = compile(ast.Expression(guard), "<manager supervision guard>", "eval")
    trackers = {name: scope["FrequencyTracker"](2.0, 100, False) for name in ("deviceState", "managerState")}
    app = Engagement()
    checks = []
    count = {name: 0 for name in trackers}
    manager_last = 0.0

    def receive(name, ts):
      track = trackers[name]
      track.record_recv_time(ts)
      count[name] += 1
      if count[name] > 1 and not track.valid:
        checks.append((name, ts))

    def supervise(now, updated):
      nonlocal manager_last
      sm = SimpleNamespace(updated={"deviceState": updated})
      if eval(manager_due, {}, dict(sm=sm, now=now, supervised_at=manager_last)):
        receive("managerState", now)
        manager_last = now

    for i in range(17):
      app.disk.now = max(10.0 + i * 0.5, app.disk.now + 0.5)
      app.disk.delay = 2.5 if i == 8 else 0.0
      app.tick(True, i >= 8)
      receive("deviceState", app.disk.now)
      # If hardwared misses a cycle, manager falls back to its one-second poll.
      while manager_last and manager_last + 1.0 < app.disk.now:
        supervise(manager_last + 1.0, False)
      supervise(app.disk.now, True)
    self.assertEqual(checks, [])
    self.assertEqual(count, {"deviceState": 17, "managerState": 17})
    self.assertIn(True, app.disk.pending)
    app.disk.finish_writes()
    self.assertIs(app.disk.saved, True)


if __name__ == "__main__":
  unittest.main()
