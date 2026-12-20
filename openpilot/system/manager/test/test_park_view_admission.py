from types import SimpleNamespace as NS
import unittest

from openpilot.system.manager.park_view import ParkViewAdmission, _fresh_message, _park_witness_deadline
from openpilot.system.parkview.status import CAR_MAX_AGE_NS, DEVICE_MAX_AGE_NS, STATE_MAX_AGE_NS


NOW = 20_000_000_000
BOOT = 40_000_000_000
SESSION = 10_000_000_000
TICK = 100_000_000
EXPECTED_DWELL_NS = 60_000_000_000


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
    return self.deadline() is not None

  def deadline(self):
    device = _fresh_message(self, 'deviceState', NOW, DEVICE_MAX_AGE_NS)
    return _park_witness_deadline(self, NOW, BOOT, device) if device is not None else None

  def update_witnesses(self, now, boot):
    for service in ('deviceState', 'carState', 'carControl', 'selfdriveState'):
      self.logMonoTime[service] = now - 1
    self.logMonoTime['pandaStates'] = boot - 1

  def enter_deep_park(self):
    self['deviceState'].started = False
    self['deviceState'].startedMonoTime = 0
    self['deviceState'].pv5ParkOffroad = True
    for stopped in ('carParams', 'carState', 'carControl', 'selfdriveState'):
      self.valid[stopped] = False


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
    self.assertEqual(sm.deadline(),
                     (NOW + CAR_MAX_AGE_NS - 1, BOOT + CAR_MAX_AGE_NS - 1))
    sm.logMonoTime['carControl'] = NOW - STATE_MAX_AGE_NS + 7
    self.assertEqual(sm.deadline(), (NOW + 7, BOOT + 7))
    sm.logMonoTime['pandaStates'] = BOOT - DEVICE_MAX_AGE_NS + 3
    self.assertEqual(sm.deadline(), (NOW + 7, BOOT + 3))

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
    sm.enter_deep_park()
    self.assertTrue(sm.admitted())
    self.assertEqual(sm.deadline(),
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


class TestParkViewDwell(unittest.TestCase):
  def setUp(self):
    self.sm = SubMaster()
    self.gate = ParkViewAdmission()

  def assert_waiting_until_threshold(self, start=0):
    for elapsed in range(start, start + EXPECTED_DWELL_NS, TICK):
      self.sm.update_witnesses(NOW + elapsed, BOOT + elapsed)
      self.assertIsNone(self.gate.update(self.sm, NOW + elapsed, BOOT + elapsed))
    self.assertTrue(self.gate.watching)

  def test_exact_threshold_and_cold_manager(self):
    self.assert_waiting_until_threshold()
    elapsed = EXPECTED_DWELL_NS
    self.sm.update_witnesses(NOW + elapsed - 1, BOOT + elapsed - 1)
    self.assertIsNone(self.gate.update(self.sm, NOW + elapsed - 1, BOOT + elapsed - 1))
    self.sm.update_witnesses(NOW + elapsed, BOOT + elapsed)
    self.assertIsNotNone(self.gate.update(self.sm, NOW + elapsed, BOOT + elapsed))
    restarted = ParkViewAdmission()
    self.assertIsNone(restarted.update(self.sm, NOW + elapsed, BOOT + elapsed))

  def test_observed_shift_requires_new_full_dwell(self):
    self.assert_waiting_until_threshold()
    elapsed = EXPECTED_DWELL_NS
    self.sm.update_witnesses(NOW + elapsed, BOOT + elapsed)
    self.sm['carState'].gearShifter = 'drive'
    self.assertIsNone(self.gate.update(self.sm, NOW + elapsed, BOOT + elapsed))
    self.assertFalse(self.gate.watching)
    self.sm['carState'].gearShifter = 'park'
    self.assert_waiting_until_threshold(elapsed + TICK)
    elapsed += TICK + EXPECTED_DWELL_NS
    self.sm.update_witnesses(NOW + elapsed, BOOT + elapsed)
    self.assertIsNotNone(self.gate.update(self.sm, NOW + elapsed, BOOT + elapsed))

  def test_missing_and_discontinuous_evidence_restarts_dwell(self):
    elapsed = EXPECTED_DWELL_NS
    for fault in ('monotonic_gap', 'boot_gap', 'boot_reversal', 'stale', 'invalid', 'session', 'stamp_reversal'):
      with self.subTest(fault=fault):
        self.setUp()
        self.assert_waiting_until_threshold()
        now, boot = NOW + elapsed, BOOT + elapsed
        if fault == 'monotonic_gap':
          now += CAR_MAX_AGE_NS
        elif fault == 'boot_gap':
          boot += CAR_MAX_AGE_NS
        elif fault == 'boot_reversal':
          boot -= 2 * TICK
        self.sm.update_witnesses(now, boot)
        if fault == 'stale':
          self.sm.logMonoTime['carState'] = now - CAR_MAX_AGE_NS
        elif fault == 'invalid':
          self.sm.valid['carControl'] = False
        elif fault == 'session':
          self.sm['deviceState'].startedMonoTime = self.sm.logMonoTime['carParams'] = now - 2
        elif fault == 'stamp_reversal':
          self.sm.logMonoTime['carState'] -= 2 * TICK
        self.assertIsNone(self.gate.update(self.sm, now, boot))
        self.assertEqual(self.gate.watching, fault not in ('stale', 'invalid'))

  def test_deep_attestation_preserves_access_without_repeating_dwell(self):
    self.assert_waiting_until_threshold()
    elapsed = EXPECTED_DWELL_NS
    now, boot = NOW + elapsed, BOOT + elapsed
    self.sm.enter_deep_park()
    self.sm.update_witnesses(now, boot)
    self.assertIsNotNone(self.gate.update(self.sm, now, boot))
    self.assertIsNotNone(ParkViewAdmission().update(self.sm, now, boot))
    self.sm['deviceState'].pv5ParkWakePending = True
    self.assertIsNone(self.gate.update(self.sm, now, boot))
    self.assertFalse(self.gate.watching)
    self.sm['deviceState'].pv5ParkWakePending = False
    self.assertIsNone(self.gate.update(self.sm, now + DEVICE_MAX_AGE_NS, boot + DEVICE_MAX_AGE_NS))

  def test_old_deep_witness_cannot_be_rebased_across_suspend(self):
    self.sm.enter_deep_park()
    deadline = self.gate.update(self.sm, NOW, BOOT)
    self.assertIsNotNone(deadline)
    self.assertEqual(self.gate.update(self.sm, NOW + TICK, BOOT + 2 * TICK), deadline)
    self.assertIsNone(self.gate.update(self.sm, NOW + TICK, BOOT + DEVICE_MAX_AGE_NS))
    self.assertIsNone(self.gate.update(self.sm, NOW + TICK, BOOT + 2 * DEVICE_MAX_AGE_NS))

  def test_denied_deep_sample_cannot_become_fresh_after_suspend(self):
    self.sm.enter_deep_park()
    self.sm.valid['carState'] = True
    self.sm['carState'].gearShifter = 'reverse'
    self.assertIsNone(self.gate.update(self.sm, NOW, BOOT))
    # Outgoing gear has since expired, but so has the old deep attestation.
    self.assertIsNone(self.gate.update(self.sm, NOW + CAR_MAX_AGE_NS, BOOT + DEVICE_MAX_AGE_NS))

  def test_contradicted_deep_sample_requires_a_new_attestation(self):
    self.sm.enter_deep_park()
    self.assertIsNotNone(self.gate.update(self.sm, NOW, BOOT))
    self.sm.valid['carState'] = True
    self.sm['carState'].gearShifter = 'reverse'
    self.assertIsNone(self.gate.update(self.sm, NOW + TICK, BOOT + TICK))
    now, boot = NOW + CAR_MAX_AGE_NS, BOOT + CAR_MAX_AGE_NS
    self.assertIsNone(self.gate.update(self.sm, now, boot))  # Contradictory gear aged out.
    self.sm.logMonoTime['deviceState'] = now
    self.assertIsNotNone(self.gate.update(self.sm, now, boot))
    self.sm['deviceState'].pv5ParkWakePending = True
    self.sm.logMonoTime['deviceState'] = now + TICK
    self.assertIsNone(self.gate.update(self.sm, now + TICK, boot + TICK))
    self.sm['deviceState'].pv5ParkWakePending = False
    self.sm.logMonoTime['deviceState'] = now
    self.assertIsNone(self.gate.update(self.sm, now + TICK, boot + TICK))  # Replayed pre-wake attestation.
