from types import SimpleNamespace

import pytest

from openpilot.cereal import car
from openpilot.selfdrive.car import cruise


class CruiseHarness:
  start_ns = 10_000_000_000

  def __init__(self, monkeypatch, *, set_speed=80, limit=84, is_metric=True,
               fingerprint="KIA_PV5", pcm=False, passive=False):
    monkeypatch.setattr(cruise, "Params", lambda *args: SimpleNamespace(
      get_bool=lambda _: False, get_float=lambda _: 0,
      get_int=lambda key: {"CruiseButtonLongDelay": 40, "CruiseSpeedUnit": 10, "CruiseSpeedUnitBasic": 1}.get(key, 0),
    ))
    self.helper = cruise.VCruiseCarrot(car.CarParams.new_message(
      carFingerprint=fingerprint, pcmCruise=pcm, openpilotLongitudinalControl=not pcm, passive=passive,
    ))
    self.helper.bluetooth_commands = SimpleNamespace(read=lambda **_: None)
    self.helper.v_cruise_kph = self.helper.v_cruise_cluster_kph = set_speed
    self.helper.enabled_last = self.helper.cruise_state_available_last = True
    self.helper._gas_pressed_count = self.helper._brake_pressed_count = -10
    self.is_metric = is_metric
    self.control = car.CarControl.new_message(enabled=True, longActive=True)
    self.state = car.CarState.new_message(
      canValid=True, vEgo=20, vEgoCluster=20, gearShifter="drive", cruiseState={"available": True},
    )
    self.sm = ButtonInputs(self.control, limit, self.start_ns)

  def tick(self, ms, physical=None, *, events=(), source_ms=None):
    self.state.buttonEvents = [{"type": name, "pressed": pressed} for name, pressed in events]
    now_ns = self.start_ns + ms * 1_000_000
    self.sm.recv_time["carrotMan"] = now_ns * 1e-9
    sample_ns = now_ns if source_ms is None else self.start_ns + source_ms * 1_000_000
    sample = None if physical is None else (getattr(cruise.ButtonType, physical), sample_ns)
    self.helper.update_v_cruise(self.state, self.sm, self.is_metric, button_sample=sample, now_ns=now_ns)
    assert self.helper.v_cruise_kph == self.helper.v_cruise_cluster_kph
    return self.helper.v_cruise_kph


class ButtonInputs:
  def __init__(self, control, limit, posted_ns):
    self.alive = {"carrotMan": True, "longitudinalPlan": False, "radarState": False, "drivingModelData": False}
    self.seen = {"carrotMan": True}
    self.recv_time = {"carrotMan": posted_ns * 1e-9}
    self.valid = {"carrotMan": True}
    self.healthy = True
    self.messages = {
      "carControl": control,
      "carrotMan": SimpleNamespace(postedSpeedLimitKph=limit, postedSpeedLimitMonoTime=posted_ns,
                                   desiredSpeed=250, nRoadLimitSpeed=limit, carrotCmdIndex=0, carrotCmd="", carrotArg=""),
    }

  def __getitem__(self, key):
    return self.messages[key]

  def all_checks(self, _):
    return self.healthy


@pytest.mark.parametrize("start,limit,button", [(80, 84, "accelCruise"), (85, 82, "decelCruise")])
@pytest.mark.parametrize("is_metric", [True, False])
@pytest.mark.parametrize("release_at_deadline", [True, False])
def test_posted_limit_uses_one_physical_second(monkeypatch, start, limit, button, is_metric, release_at_deadline):
  inputs = CruiseHarness(monkeypatch, set_speed=start, limit=limit, is_metric=is_metric)
  assert inputs.tick(0, button, events=[(button, True)]) == start
  for ms in range(10, 1000, 10):
    assert inputs.tick(ms, button) == start
  if release_at_deadline:
    assert inputs.tick(1000, "unknown", events=[(button, False)]) == limit
  else:
    # A scheduler tick at one second cannot make a pre-deadline CAN sample newer.
    assert inputs.tick(1000, button, source_ms=990) == start
    for ms in range(1010, 1520, 10):
      assert inputs.tick(ms, button) == limit
    assert inputs.tick(1520, "unknown", events=[(button, False)]) == limit


@pytest.mark.parametrize("release_ms", [100, 500, 990])
@pytest.mark.parametrize("button,limit,tap_speed", [("accelCruise", 84, 81), ("decelCruise", 76, 79)])
def test_early_release_preserves_taps_and_cancels_holds(monkeypatch, release_ms, button, limit, tap_speed):
  inputs = CruiseHarness(monkeypatch, limit=limit)
  inputs.tick(0, button, events=[(button, True)])
  for ms in range(10, release_ms, 10):
    assert inputs.tick(ms, button) == 80
  expected = tap_speed if release_ms == 100 else 80
  assert inputs.tick(release_ms, "unknown", events=[(button, False)]) == expected


@pytest.mark.parametrize("case", ["button", "data", "control", "changed", "brake", "gas", "regen", "acc_fault",
                                  "cancel", "main", "soft_hold", "standstill"])
def test_cancelled_hold_drops_steps_and_rearms_after_release(monkeypatch, case):
  inputs = CruiseHarness(monkeypatch)
  button = "accelCruise"
  inputs.tick(0, button, events=[(button, True)])
  for ms in range(10, 700, 10):
    assert inputs.tick(ms, button) == 80
  events = ()
  sample = button
  if case == "button":
    sample = None
  elif case == "data":
    inputs.sm.valid["carrotMan"] = False
  elif case == "control":
    inputs.sm.healthy = False
  elif case == "changed":
    inputs.sm["carrotMan"].postedSpeedLimitKph = 86
  elif case == "brake":
    inputs.state.brakePressed = True
  elif case == "gas":
    inputs.state.gasPressed = True
  elif case == "regen":
    inputs.state.regenBraking = True
  elif case == "acc_fault":
    inputs.state.accFaulted = True
  elif case in ("cancel", "main"):
    events = [("cancel" if case == "cancel" else "mainCruise", True)]
  elif case == "soft_hold":
    inputs.state.brakeHoldActive = True
  elif case == "standstill":
    inputs.state.standstill = True
  inputs.tick(700, sample, events=events)
  inputs.state.brakePressed = inputs.state.gasPressed = inputs.state.brakeHoldActive = inputs.state.standstill = False
  inputs.state.regenBraking = inputs.state.accFaulted = False
  inputs.sm.valid["carrotMan"] = inputs.sm.healthy = True
  # Normal pedal-release handlers still own the set speed on their frames.
  speed = {"brake": 72, "gas": 90}.get(case, 80)
  inputs.sm["carrotMan"].postedSpeedLimitKph = speed + 4
  for ms in range(710, 1500, 10):
    assert inputs.tick(ms, button) == speed
  # The neutral sample clears the press even if its release edge is missing.
  assert inputs.tick(1500, "unknown") == speed
  assert inputs.helper.button_cnt == 0
  assert inputs.tick(1510, button, events=[(button, True)]) == speed
  for ms in range(1520, 2510, 10):
    assert inputs.tick(ms, button) == speed
  assert inputs.tick(2510, button) == speed + 4


@pytest.mark.parametrize("fingerprint,pcm,posted,control,passive", [
  ("KIA_PV5", False, 79, True, False), ("KIA_PV5", False, 0, True, False), ("KIA_PV5", False, 150, True, False),
  ("KIA_PV5", True, 84, True, False), ("KIA_EV9", False, 84, True, False), ("KIA_PV5", False, 84, False, False),
  ("KIA_PV5", False, 84, True, True),
])
def test_unqualified_or_unowned_press_keeps_existing_repeat_timing(monkeypatch, fingerprint, pcm, posted, control, passive):
  inputs = CruiseHarness(monkeypatch, fingerprint=fingerprint, pcm=pcm, limit=posted, passive=passive)
  inputs.control.longActive = control
  button = "accelCruise"
  inputs.tick(0, button, events=[(button, True)])
  for ms in range(10, 400, 10):
    assert inputs.tick(ms, button) == 80
  assert inputs.tick(400, button) == 90


def test_bluetooth_long_never_uses_posted_limit(monkeypatch):
  inputs = CruiseHarness(monkeypatch)
  inputs.helper.bluetooth_commands = SimpleNamespace(read=lambda allowed: "accelCruiseLong" if allowed else None)
  assert inputs.tick(0, "unknown") == 90
  assert inputs.helper._posted_limit_hold is None
