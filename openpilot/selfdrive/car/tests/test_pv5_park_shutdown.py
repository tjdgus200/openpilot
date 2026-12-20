from openpilot.cereal import car, log
from openpilot.selfdrive.car import car_specific
from openpilot.selfdrive.car.car_specific import CarSpecificEvents, PARK_SHUTDOWN_HOLD_NS


EventName = log.OnroadEvent.EventName
ButtonType = car.CarState.ButtonEvent.Type
NS_PER_MS = 1_000_000


class ShutdownParams:
  def __init__(self):
    self.writes = []

  def get_bool(self, _key):
    return False

  def put_bool(self, key, value):
    self.writes.append((key, value))


class ParkCancelHarness:
  def __init__(self, monkeypatch, *, fingerprint="KIA_PV5", brand="hyundai", pcm=False, not_car=False):
    self.params = ShutdownParams()
    monkeypatch.setattr(car_specific, "Params", lambda: self.params)
    self.CP = car.CarParams.new_message(
      brand=brand, carFingerprint=fingerprint, pcmCruise=pcm, notCar=not_car,
    )
    self.events = CarSpecificEvents(self.CP)
    self.CS_prev = car.CarState.new_message()
    self.CC = car.CarControl.new_message()

  def tick(self, stamp_ns, *, press=None, gear="park", can_valid=True, fresh=None, now_ns=None):
    CS = car.CarState.new_message(
      canValid=can_valid, canTimeout=not can_valid, gearShifter=gear,
      cruiseState={"available": True},
    )
    CS.buttonEvents = [] if press is None else [
      car.CarState.ButtonEvent.new_message(type=ButtonType.cancel, pressed=press)
    ]
    if fresh is None:
      fresh = can_valid
    if now_ns is None:
      now_ns = stamp_ns

    # Mirror SelfdriveState.update_events(): observe before update() on valid
    # CAN and reset explicitly on invalid CAN, where update() is skipped.
    if can_valid:
      self.events.observe_park_cancel(CS, fresh=fresh, stamp_ns=stamp_ns, now_ns=now_ns)
    else:
      self.events.reset_park_cancel()
    if can_valid:
      return self.events.update(CS, self.CS_prev, self.CC)
    return None


def test_pv5_park_shutdown_requires_one_second_of_fresh_cancel_hold(monkeypatch):
  h = ParkCancelHarness(monkeypatch)

  assert EventName.buttonCancel in h.tick(1_000_000_000, press=True).names
  for elapsed_ms in range(10, 1_000, 10):
    h.tick(1_000_000_000 + elapsed_ms * NS_PER_MS)
  assert h.params.writes == []

  h.tick(1_000_000_000 + PARK_SHUTDOWN_HOLD_NS)
  assert h.params.writes == [("DoShutdown", True)]
  h.tick(1_000_000_000 + PARK_SHUTDOWN_HOLD_NS + NS_PER_MS)
  assert h.params.writes == [("DoShutdown", True)]


def test_short_press_keeps_button_cancel_but_does_not_shutdown(monkeypatch):
  h = ParkCancelHarness(monkeypatch)

  pressed = h.tick(2_000_000_000, press=True)
  released = h.tick(2_050_000_000, press=False)
  assert EventName.buttonCancel in pressed.names
  assert EventName.buttonCancel in released.names
  for elapsed_ms in range(60, 1_100, 10):
    h.tick(2_000_000_000 + elapsed_ms * NS_PER_MS)
  assert h.params.writes == []


def test_invalid_can_resets_hold_and_release_cannot_rearm(monkeypatch):
  h = ParkCancelHarness(monkeypatch)
  h.tick(3_000_000_000, press=True)
  # Production skips CarSpecificEvents.update() on this invalid-CAN tick.
  h.tick(3_030_000_000, can_valid=False)
  for elapsed_ms in range(40, 1_100, 10):
    h.tick(3_000_000_000 + elapsed_ms * NS_PER_MS)
  assert h.params.writes == []

  h.tick(4_100_000_000, press=False)
  h.tick(4_200_000_000, press=True)
  for elapsed_ms in range(10, 1_001, 10):
    h.tick(4_200_000_000 + elapsed_ms * NS_PER_MS)
  assert h.params.writes == [("DoShutdown", True)]


def test_leaving_and_reentering_park_does_not_resume_old_press(monkeypatch):
  h = ParkCancelHarness(monkeypatch)
  h.tick(6_000_000_000, press=True)
  h.tick(6_500_000_000, gear="drive")
  for elapsed_ms in range(510, 1_100, 10):
    h.tick(6_000_000_000 + elapsed_ms * NS_PER_MS)
  assert h.params.writes == []


def test_repeated_car_state_timestamp_does_not_accumulate_hold(monkeypatch):
  h = ParkCancelHarness(monkeypatch)
  start_ns = 6_500_000_000
  h.tick(start_ns, press=True)
  for elapsed_ms in range(10, 1_100, 10):
    h.tick(start_ns, now_ns=start_ns + elapsed_ms * NS_PER_MS)
  assert h.params.writes == []


def test_non_pv5_keeps_wip_one_second_hold_and_cancel_event(monkeypatch):
  h = ParkCancelHarness(monkeypatch, fingerprint="KIA_EV9")
  pressed = h.tick(7_000_000_000, press=True)
  assert h.params.writes == []
  for elapsed_ms in range(10, 990, 10):
    h.tick(7_000_000_000 + elapsed_ms * NS_PER_MS)
  assert h.params.writes == []
  h.tick(7_990_000_000)
  released = h.tick(8_050_000_000, press=False)
  assert EventName.buttonCancel in pressed.names
  assert EventName.buttonCancel in released.names
  assert h.params.writes == [("DoShutdown", True)]


def test_pv5_pcm_stock_cancel_gate_still_blocks_shutdown(monkeypatch):
  h = ParkCancelHarness(monkeypatch, pcm=True)
  pressed = h.tick(8_000_000_000, press=True)
  assert EventName.buttonCancel not in pressed.names
  h.tick(9_100_000_000)
  assert h.params.writes == []
