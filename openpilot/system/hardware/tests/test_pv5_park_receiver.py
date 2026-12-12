from collections import deque
from types import SimpleNamespace

import pytest

from opendbc.can.packer import CANPacker
from opendbc.car import Bus
from opendbc.car.hyundai.values import CAR, DBC, HyundaiExtFlags, HyundaiFlags
from openpilot.system.hardware import pv5_park_receiver as rx


@pytest.fixture(params=[False, True], ids=["pedal-gear", "separate-gear"])
def rig(request, monkeypatch):
  alternate = request.param
  cp = SimpleNamespace(notCar=False, brand="hyundai", carFingerprint=CAR.KIA_PV5,
                       flags=HyundaiFlags.EV | HyundaiFlags.CANFD, safetyConfigs=[None],
                       extFlags=HyundaiExtFlags.CANFD_GEARS_69 if alternate else 0)
  witness = rx.ParkReceiver(cp)
  packer = CANPacker(DBC[CAR.KIA_PV5][Bus.pt])
  queue = deque()
  now = [1_000_000_000]
  monkeypatch.setattr(witness, "_clock", lambda: now[0])
  monkeypatch.setattr(rx.messaging, "sub_sock", lambda endpoint: queue)
  monkeypatch.setattr(rx.messaging, "recv_one_or_none", lambda socket: socket.popleft() if socket else None)
  def packet(seq, gear=0, pedal=0, wheel=0, bus=0):
    fields = {"ACCELERATOR": {"ACCELERATOR_PEDAL": pedal, "COUNTER": (254 + 2 * seq) % 256},
              "WHEEL_SPEEDS": {"WHEEL_SPEED_4": wheel, "COUNTER": (255 + seq) % 256}}
    if alternate:
      fields["GEAR"] = {"GEAR": gear, "COUNTER": (255 + seq) % 256}
    else:
      fields["ACCELERATOR"]["GEAR"] = gear
    frames = []
    for name, values in fields.items():
      addr, dat, src = packer.make_can_msg(name, bus, values)
      frames.append(SimpleNamespace(address=addr, dat=dat, src=src))
    return SimpleNamespace(valid=True, logMonoTime=now[0], can=frames)
  assert not witness.parked()
  return witness, queue, now, packet


def arm(rig):
  witness, queue, now, packet = rig
  queue.append(packet(0))
  assert not witness.parked()
  now[0] += 10_000_000
  queue.append(packet(1))
  assert witness.parked()


def test_timeout(rig):
  arm(rig)
  witness, _, now, _ = rig
  now[0] += rx.MAX_AGE_NS + 1
  assert not witness.parked()


@pytest.mark.parametrize("change", [{"gear": 5}, {"gear": 7}, {"gear": 2}, {"pedal": 1}, {"wheel": 0.03125}])
def test_transient_revokes_whole_batch(rig, change):
  arm(rig)
  witness, queue, _, packet = rig
  event = packet(2, **change)
  event.can.extend(packet(3).can)
  queue.append(event)
  assert not witness.parked()


@pytest.mark.parametrize("fault", ["crc", "length", "counter", "future", "old", "invalid", "overflow", "reverse-clock"])
def test_fault(rig, fault):
  arm(rig)
  witness, queue, now, packet = rig
  event = packet(1 if fault == "counter" else 2)
  if fault == "crc":
    data = bytearray(event.can[0].dat)
    data[0] ^= 1
    event.can[0].dat = bytes(data)
  elif fault == "length":
    event.can[0].dat = event.can[0].dat[:-1]
  elif fault == "future":
    event.logMonoTime += 1
  elif fault == "old":
    event.logMonoTime -= 1
  elif fault == "invalid":
    event.valid = False
  elif fault == "overflow":
    queue.extend(SimpleNamespace(valid=True, logMonoTime=now[0], can=[]) for _ in range(rx.MAX_EVENTS))
  elif fault == "reverse-clock":
    now[0] -= 1
  queue.append(event)
  assert not witness.parked()


def test_wrong_bus_cannot_arm(rig):
  witness, queue, _, packet = rig
  queue.extend([packet(0, bus=1), packet(1, bus=1)])
  assert not witness.parked()
