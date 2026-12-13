from types import SimpleNamespace as NS
import unittest

from openpilot.system.manager.park_view import park_view_deadline
from openpilot.system.parkview.status import CAR_MAX_AGE_NS, DEVICE_MAX_AGE_NS, STATE_MAX_AGE_NS


NOW = 20_000_000_000
BOOT = 40_000_000_000
SESSION = 10_000_000_000


class SubMaster(dict):
  def __init__(self):
    super().__init__(
      deviceState=NS(started=True, startedMonoTime=SESSION, pv5ParkOffroad=False, pv5ParkWakePending=False),
      carParams=NS(brand='hyundai', carFingerprint='KIA_PV5', notCar=False, passive=False),
      carState=NS(gearShifter='park', canValid=True, canTimeout=False, standstill=True, vEgo=0., vEgoRaw=0., gasPressed=False),
      carControl=NS(enabled=False, latActive=False, longActive=False),
      selfdriveState=NS(enabled=False, active=False, state='disabled'),
      pandaStates=[NS(pandaType='redPanda', ignitionLine=True, ignitionCan=False)],
    )
    self.valid = dict.fromkeys(self, True)
    self.logMonoTime = dict.fromkeys(self, NOW - 1)
    self.logMonoTime['carParams'] = SESSION
    self.logMonoTime['pandaStates'] = BOOT - 1

  def admitted(self):
    return park_view_deadline(self, NOW, BOOT) is not None


class TestParkViewAdmission(unittest.TestCase):
  def test_live_normal_park_and_shift_even_before_device_state_changes(self):
    sm = SubMaster()
    self.assertTrue(sm.admitted())
    for gear in ('drive', 'reverse', 'neutral', 'unknown'):
      with self.subTest(gear=gear):
        sm['carState'].gearShifter = gear
        self.assertFalse(sm.admitted())
    sm['carState'].gearShifter = 'park'
    self.assertTrue(sm.admitted())

  def test_old_session_and_clock_boundaries(self):
    for service, stamp in (
      ('deviceState', NOW - DEVICE_MAX_AGE_NS),
      ('carParams', SESSION - 1),
      ('carParams', NOW + 1),
      ('carState', NOW - CAR_MAX_AGE_NS),
      ('carControl', SESSION),
      ('selfdriveState', NOW - STATE_MAX_AGE_NS),
      ('pandaStates', BOOT - DEVICE_MAX_AGE_NS),
      ('pandaStates', BOOT + 1),
    ):
      with self.subTest(service=service, stamp=stamp):
        sm = SubMaster()
        sm.logMonoTime[service] = stamp
        self.assertFalse(sm.admitted())

  def test_deadline_is_bounded_by_the_oldest_required_observation(self):
    sm = SubMaster()
    self.assertEqual(park_view_deadline(sm, NOW, BOOT),
                     (NOW + CAR_MAX_AGE_NS - 1, BOOT + CAR_MAX_AGE_NS - 1))
    sm.logMonoTime['carControl'] = NOW - STATE_MAX_AGE_NS + 7
    self.assertEqual(park_view_deadline(sm, NOW, BOOT), (NOW + 7, BOOT + 7))
    sm.logMonoTime['pandaStates'] = BOOT - DEVICE_MAX_AGE_NS + 3
    self.assertEqual(park_view_deadline(sm, NOW, BOOT), (NOW + 7, BOOT + 3))

  def test_live_denials(self):
    for service, field, value in (
      ('carParams', 'carFingerprint', 'KIA_EV9'),
      ('carParams', 'notCar', True),
      ('carParams', 'passive', True),
      ('deviceState', 'pv5ParkWakePending', True),
      ('carState', 'canValid', False),
      ('carState', 'canTimeout', True),
      ('carState', 'standstill', False),
      ('carState', 'vEgoRaw', float('nan')),
      ('carState', 'gasPressed', True),
      ('carControl', 'latActive', True),
      ('carControl', 'longActive', True),
      ('selfdriveState', 'active', True),
    ):
      with self.subTest(service=service, field=field):
        sm = SubMaster()
        setattr(sm[service], field, value)
        self.assertFalse(sm.admitted())
    sm = SubMaster()
    sm['pandaStates'][0].pandaType = 'unknown'
    self.assertFalse(sm.admitted())
    sm['pandaStates'][0].pandaType = 'redPanda'
    sm['pandaStates'][0].ignitionLine = False
    self.assertFalse(sm.admitted())

  def test_deep_park_with_stopped_driving_stack_and_wake(self):
    sm = SubMaster()
    sm['deviceState'].started = False
    sm['deviceState'].startedMonoTime = 0
    sm['deviceState'].pv5ParkOffroad = True
    for stopped in ('carParams', 'carState', 'carControl', 'selfdriveState'):
      sm.valid[stopped] = False
    self.assertTrue(sm.admitted())
    self.assertEqual(park_view_deadline(sm, NOW, BOOT),
                     (NOW + DEVICE_MAX_AGE_NS - 1, BOOT + DEVICE_MAX_AGE_NS - 1))

    sm.valid['carState'] = True
    sm['carState'].gearShifter = 'reverse'
    self.assertFalse(sm.admitted())  # a fresh contradiction
    sm.logMonoTime['carState'] -= CAR_MAX_AGE_NS
    self.assertTrue(sm.admitted())  # retired data has no vote
    sm['deviceState'].pv5ParkWakePending = True
    self.assertFalse(sm.admitted())
    sm['deviceState'].pv5ParkWakePending = False
    sm.logMonoTime['deviceState'] = NOW - DEVICE_MAX_AGE_NS
    self.assertFalse(sm.admitted())
