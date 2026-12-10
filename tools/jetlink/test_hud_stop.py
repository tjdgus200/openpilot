"""Replay synthetic PV5 CAN with real HUD sender/receiver entry points."""
from binascii import crc_hqx
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from hud_stop import GRADE_ADDRESS, WHEEL_ADDRESS, StopMotion, age_stop_packet, stop_state


def can_frame(address, counter, *, counts=(0, 0, 0, 0), grade=0, moving=False, src=0):
  size, crc_xor = (24, 0x819D) if address == WHEEL_ADDRESS else (32, 0x9F5B)
  data = bytearray(size)
  data[2] = counter
  if address == WHEEL_ADDRESS:
    data[3:7] = bytes(counts)
    data[8] = int(moving)
  else:
    # Include unrelated surrounding bits to exercise the exact 173+8 field.
    data[21:23] = ((grade & 0xff) << 5 | 0xe01f).to_bytes(2, 'little')
  data[:2] = (crc_hqx(data[2:] + address.to_bytes(2, 'little'), 0) ^ crc_xor).to_bytes(2, 'little')
  return SimpleNamespace(address=address, dat=bytes(data), src=src)


def event(stamp, *frames):
  return SimpleNamespace(logMonoTime=round(stamp * 1e9), valid=True, can=frames)


class SubMaster(dict):
  def __init__(self, *, speed=0., standstill=True, gear='drive', fingerprint='KIA_PV5', not_car=False):
    super().__init__(carParams=SimpleNamespace(carFingerprint=fingerprint, notCar=not_car),
                     carState=SimpleNamespace(canValid=True, canTimeout=False, vEgoRaw=speed,
                                              standstill=standstill, gearShifter=gear))
    self.valid = {'carParams': True, 'carState': True}
    self.alive = {'carState': True}
    self.recv_time = {'carState': 100.}
    self.logMonoTime = {'carState': 100_000_000_000}


class StopMotionTest(unittest.TestCase):
  def setUp(self):
    self.motion = StopMotion()
    self.motion.configure(stop_state(SubMaster(), 100.01), 100.01)

  def wheel(self, tick, counter, counts=(0, 0, 0, 0), *, moving=False):
    frame = can_frame(WHEEL_ADDRESS, counter, counts=counts, moving=moving)
    self.motion.feed(frame.address, frame.dat, 100. + tick / 100)

  def test_exact_raw_stop_or_park(self):
    for kwargs, eligible in (({}, True), ({'speed': .001}, False),
                             ({'standstill': False}, False),
                             ({'gear': 'park', 'speed': .001, 'standstill': False}, True)):
      with self.subTest(kwargs=kwargs):
        park, zero, _ = stop_state(SubMaster(**kwargs), 100.1)
        self.assertEqual(park or zero, eligible)
    for kwargs in ({'speed': float('nan')}, {'fingerprint': 'KIA_EV6'}, {'not_car': True}, {'gear': 'unknown'}):
      self.assertIsNone(stop_state(SubMaster(**kwargs), 100.1))
    self.assertIsNone(stop_state(SubMaster(), 100.31))
    sm = SubMaster()
    sm['carState'].canTimeout = True
    self.assertIsNone(stop_state(sm, 100.1))

  def test_modulo_wheel_and_frame_wrap_with_staggered_pulses(self):
    self.wheel(1, 254, (254, 254, 254, 254))
    self.assertIsNone(self.motion.packet(100.015)[1])
    self.wheel(2, 255, (0, 254, 254, 254))
    self.assertEqual(self.motion.packet(100.025)[1], 0)
    self.wheel(3, 0, (0, 0, 254, 254))
    self.assertEqual(self.motion.packet(100.035)[1], 0)
    self.wheel(4, 1, (0, 0, 0, 254))
    self.assertEqual(self.motion.packet(100.045)[1], 2)
    self.wheel(5, 2, (1, 1, 1, 1))
    self.assertEqual(self.motion.packet(100.055)[1], 4)

  def test_braked_exact_zero_counts_confirmed_wheel_pulses(self):
    sm = SubMaster()
    sm['carState'].brakePressed = True
    self.motion.configure(stop_state(sm, 100.01), 100.01)
    self.wheel(1, 1)
    self.wheel(2, 2, (1, 1, 1, 0))
    self.assertEqual(self.motion.packet(100.025)[1], 2)

  def test_outlier_and_its_return_never_create_travel(self):
    self.wheel(1, 1)
    self.wheel(2, 2, (30, 0, 0, 0))
    self.wheel(3, 3)
    self.assertEqual(self.motion.packet(100.035)[1], 0)
    self.wheel(4, 4, (30, 1, 1, 1))
    self.assertEqual(self.motion.packet(100.045)[1], 2)

  def test_packet_sequence_loss_needs_confirmed_departure(self):
    self.wheel(1, 1)
    self.wheel(2, 2, (1, 1, 1, 1))
    self.wheel(4, 4, (2, 2, 2, 2))
    self.wheel(5, 5, (3, 3, 3, 3))
    self.assertIsNone(self.motion.packet(100.055)[1])
    self.motion.configure(stop_state(SubMaster(speed=.01), 100.06), 100.06)
    self.assertIsNone(self.motion.packet(100.06))
    self.motion.configure(stop_state(SubMaster(), 100.07), 100.07)
    self.wheel(7, 7)
    self.wheel(8, 8)
    self.assertEqual(self.motion.packet(100.085)[1], 0)

  def test_motion_between_updates_ends_episode_in_drive_only(self):
    self.wheel(1, 1)
    self.wheel(2, 2, (1, 1, 1, 1))
    self.wheel(3, 3, (2, 2, 2, 2), moving=True)
    self.assertIsNone(self.motion.packet(100.035))
    self.wheel(4, 4, (2, 2, 2, 2))
    self.wheel(5, 5, (2, 2, 2, 2))
    self.assertEqual(self.motion.packet(100.055)[1], 0)
    self.motion.configure(stop_state(SubMaster(gear='park', speed=.001), 100.06), 100.06)
    self.wheel(6, 6, (3, 3, 3, 3), moving=True)
    self.assertEqual(self.motion.packet(100.065)[1], 2)

  def test_gap_crc_bad_counts_and_carstate_loss(self):
    for fault in ('gap', 'crc', 'dlc', 'count', 'unknown'):
      with self.subTest(fault=fault):
        motion = StopMotion()
        state = stop_state(SubMaster(), 100.01)
        motion.configure(state, 100.01)
        first = can_frame(WHEEL_ADDRESS, 1).dat
        motion.feed(WHEEL_ADDRESS, first, 100.01)
        second = can_frame(WHEEL_ADDRESS, 2, counts=(255, 0, 0, 0) if fault == 'count' else (1, 1, 1, 1)).dat
        if fault == 'crc':
          second = bytes((second[0] ^ 1,)) + second[1:]
        elif fault == 'dlc':
          second = second[:-1]
        elif fault == 'unknown':
          motion.configure(None, 100.02)
          self.assertIsNone(motion.packet(100.02))
          motion.configure(state, 100.03)
        motion.feed(WHEEL_ADDRESS, second, 100.1 if fault == 'gap' else 100.03)
        self.assertIsNone(motion.packet(100.105)[1])
        self.assertTrue(motion.broken)

  def test_lease_has_independent_unknown_values(self):
    self.wheel(1, 1)
    self.wheel(2, 2)
    for raw in (-128, -23, -1, 0, 1, 21, 127):
      frame = can_frame(GRADE_ADDRESS, 1, grade=raw)
      self.motion.last_grade = None
      self.motion.feed(frame.address, frame.dat, 100.1)
      self.assertEqual(self.motion.packet(100.11)[3], raw)
    self.assertEqual(age_stop_packet((.30, 0, .15, -6, .45), .2)[1::2], (None, -6))
    self.assertEqual(age_stop_packet((.30, 7, .2, 0, .08), .09)[1::2], (7, None))
    self.assertIsNone(age_stop_packet((.30, 0, .15, -6, .45), .30))
    self.assertIsNone(age_stop_packet((float('inf'), 0, .15, -6, .45), .01))

  def test_battery_reader_and_snapshot_relay(self):
    from hud_battery import BatterySweeps
    from hud_protocol import age_warning_packet
    from hud import RemoteSubMaster

    sweeps = BatterySweeps(100., power_only=True)
    first = can_frame(WHEEL_ADDRESS, 1)
    mirror = can_frame(WHEEL_ADDRESS, 20, counts=(40, 40, 40, 40), src=2)
    next_wheel = can_frame(WHEEL_ADDRESS, 2, counts=(1, 1, 1, 1))
    grade = can_frame(GRADE_ADDRESS, 2, grade=-5)
    sweeps.consume(event(100.01, first, mirror), 100.03, self.motion)
    sweeps.consume(event(100.02, next_wheel, grade), 100.03, self.motion)
    packet = self.motion.packet(100.04)
    self.assertEqual(packet[1::2], (2, -5))
    record = {'sent': 100.04, 'pv5_stop_motion': packet}
    remote = RemoteSubMaster.__new__(RemoteSubMaster)
    remote.services = ()
    remote.last_received = 0.
    remote.hud_radar_refs = ()
    remote._stop_motion = None
    with patch('hud.read_snapshot', return_value=(500., record)):
      remote.update()
      self.assertEqual(remote.stop_motion(500.01), (2, -5))
      self.assertEqual(remote.stop_motion(500.24), (None, -5))
      remote.update()
      self.assertIsNone(remote.stop_motion(500.27))
    with patch('hud.read_snapshot', return_value=None):
      remote.update()
      self.assertIsNone(remote.stop_motion(500.01))
    relayed = json.loads(age_warning_packet(json.dumps(record).encode(), 100.29))
    self.assertEqual(relayed['pv5_stop_motion'][1::2], [None, -5])
    relayed = json.loads(age_warning_packet(json.dumps(record).encode(), 100.31))
    self.assertNotIn('pv5_stop_motion', relayed)


if __name__ == '__main__':
  unittest.main()
