from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

from openpilot.common import pv5_parked_dashcam as dashcam
from openpilot.common.pv5_park_ssh import MAX_WINDOW_NS, registration_deadline
from openpilot.system.hardware.pv5_park_offroad import ParkOffroad


class Samples(dict):
  def update(self, timeout):
    pass


class TestParkOffroad(unittest.TestCase):
  def setUp(self):
    self.now = 701_000_000_000
    self.session = 1.0
    self.boot_offset = 1_000_000_000_000
    self.rx = NS(ready=False, closed=False)
    self.rx.parked = lambda: self.rx.ready
    self.rx.close = lambda: setattr(self.rx, 'closed', True)
    self.stationary = NS(standstill=True, gearShifter='park', canValid=True, canTimeout=False,
                         gasPressed=False, stockAeb=False, cruiseState=NS(enabled=False), vEgo=0, vEgoRaw=0)
    self.adm = Samples(carState=self.stationary, carControl=NS(enabled=False, latActive=False, longActive=False),
                       selfdriveState=NS(parkedDashcamRequested=True, enabled=False, active=False, state='disabled',
                                         parkedDashcamBlocking=True, alertStatus='normal'))
    self.panda = NS(ignitionLine=True, ignitionCan=False, safetyModel='noOutput', pandaType='redPanda', faultStatus='none',
                    controlsAllowed=False, heartbeatLost=False, safetyRxChecksInvalid=False)
    inactive = [NS(name=n, running=False, shouldBeRunning=False) for n in ('modeld', 'dmonitoringmodeld', 'signalcolord')]
    self.sm = Samples(managerState=NS(pv5ParkTelemetryOnly=True, processes=inactive), pandaStates=[self.panda])
    self.params = {dashcam.PARAM: True, dashcam.TELEMETRY_ONLY_PARAM: True}
    self.provider = NS(get_bool=lambda k: bool(self.params.get(k)), get=self.params.get)
    for sm in (self.adm, self.sm):
      sm.valid = dict.fromkeys(sm, True)
      sm.logMonoTime = dict.fromkeys(sm, self.now)
    self.wake_deadline = None
    self.lease = ParkOffroad(lambda p: (self.rx, self.adm), lambda boot: self.wake_deadline)

  def tick(self, delta=100_000_000, running=True):
    self.now += delta
    for sm in (self.sm, self.adm):
      sm.logMonoTime = dict.fromkeys(sm, self.now)
    self.sm.logMonoTime['pandaStates'] += self.boot_offset
    return self.lease.update(self.sm, self.provider, self.session, running, self.now, self.now + self.boot_offset)

  def enter(self):
    self.assertFalse(self.tick())
    self.sm['managerState'].pv5ParkTelemetryOnly = False
    self.assertFalse(self.tick())  # This false sample causes the witness teardown.
    self.assertFalse(self.tick())  # Rearm only on a newer false publication after release.
    self.sm['managerState'].pv5ParkTelemetryOnly = True
    self.rx.ready = True
    self.assertTrue(self.tick())
    self.session = None
    self.sm['managerState'].pv5ParkTelemetryOnly = False
    self.adm.valid = dict.fromkeys(self.adm, False)
    self.assertTrue(self.tick())

  def test_dashboard_waits_for_model_process_exit_not_just_stop_request(self):
    for i in range(3):
      for fault in ('running', 'shouldBeRunning', 'absent'):
        with self.subTest(i=i, fault=fault):
          self.setUp()
          self.rx.ready = True
          procs = self.sm['managerState'].processes
          worker = procs[i]
          if fault == 'absent':
            procs.pop(i)
          else:
            setattr(worker, fault, True)
          for _ in range(20):
            self.assertFalse(self.tick())
          self.assertIsNone(self.lease.receiver)
          if fault == 'absent':
            procs.append(worker)
          else:
            setattr(worker, fault, False)
          self.assertTrue(self.tick())

  def test_wake_and_new_qualification(self):
    self.enter()
    self.rx.ready = False
    self.assertFalse(self.tick())
    self.assertTrue(self.rx.closed)
    self.session = self.now / 1e9
    self.rx.ready = True
    self.adm.valid = dict.fromkeys(self.adm, True)
    self.sm['managerState'].pv5ParkTelemetryOnly = False
    self.assertFalse(self.tick())  # Fresh false is the rearm boundary.
    self.sm['managerState'].pv5ParkTelemetryOnly = True
    self.assertTrue(self.tick())

  def test_startup_requires_current_epoch_manager_sample_then_enters_immediately(self):
    self.session = self.now / 1e9
    self.rx.ready = True
    stale_stamp = int(self.session * 1e9)
    self.sm.logMonoTime['managerState'] = stale_stamp
    self.assertFalse(self.lease.update(self.sm, self.provider, self.session, True, self.now, self.now + self.boot_offset))
    self.assertIsNone(self.lease.receiver)
    self.sm['managerState'].pv5ParkTelemetryOnly = True
    self.assertTrue(self.tick())

  def test_witness_rejects_fresh_but_pre_epoch_admission_samples(self):
    self.session = (self.now - 50_000_000) / 1e9
    self.rx.ready = True
    self.sm.logMonoTime['managerState'] = self.now
    boot = self.now + self.boot_offset
    self.sm.logMonoTime['pandaStates'] = boot
    for service in ('carState', 'carControl', 'selfdriveState'):
      self.adm.logMonoTime[service] = int(self.session * 1e9)
    self.assertFalse(self.lease.update(self.sm, self.provider, self.session, True, self.now, boot))
    self.assertFalse(self.lease.active)

    now = self.now + 100_000_000
    boot = now + self.boot_offset
    self.sm.logMonoTime['managerState'] = now
    self.sm.logMonoTime['pandaStates'] = boot
    for service in ('carState', 'carControl', 'selfdriveState'):
      self.adm.logMonoTime[service] = now
    self.assertTrue(self.lease.update(self.sm, self.provider, self.session, True, now, boot))

  def test_false_sample_before_release_cannot_rearm_park(self):
    self.enter()
    self.session = self.now / 1e9
    self.rx.ready = False
    self.sm['managerState'].pv5ParkTelemetryOnly = False
    self.assertFalse(self.tick())  # This false sample is concurrent with release.
    self.rx.ready = True
    self.adm.valid = dict.fromkeys(self.adm, True)
    self.sm['managerState'].pv5ParkTelemetryOnly = True
    self.assertFalse(self.tick())  # A later true cannot skip a fresh post-release false.
    self.sm['managerState'].pv5ParkTelemetryOnly = False
    self.assertFalse(self.tick())
    self.sm['managerState'].pv5ParkTelemetryOnly = True
    self.assertTrue(self.tick())

  def test_each_hold_failure_wakes(self):
    for fault in ('dt', 'panda', 'option', 'ignition', 'cycle'):
      with self.subTest(fault):
        self.setUp()
        self.enter()
        self.panda.controlsAllowed = fault == 'panda'
        self.panda.ignitionLine = fault != 'ignition'
        self.params[dashcam.TELEMETRY_ONLY_PARAM] = fault != 'option'
        self.assertFalse(self.tick(dashcam.FRESH_NS if fault == 'dt' else 100_000_000, fault != 'cycle'))

  def test_fresh_disabled_admission_and_stale_session(self):
    self.session = (self.now + 100_000_000 + 10_000) / 1e9
    self.assertFalse(self.tick())
    self.assertIsNone(self.lease.receiver)
    self.session = 1.0
    self.rx.ready = True
    self.adm['carControl'].enabled = True
    self.assertFalse(self.tick())
    self.adm['carControl'].enabled = False
    self.adm.valid['selfdriveState'] = False
    self.assertFalse(self.tick())
    self.adm.valid['selfdriveState'] = True
    self.sm['managerState'].pv5ParkTelemetryOnly = False
    self.assertFalse(self.tick())
    self.assertFalse(self.tick())  # New post-release false sample acknowledges teardown.
    self.sm['managerState'].pv5ParkTelemetryOnly = True
    self.assertTrue(self.tick())

  def test_quick_shift_requires_cold_manager_ack(self):
    self.enter()
    entry = self.lease.teardown_since
    self.sm['managerState'].pv5ParkTelemetryOnly = True
    self.rx.ready = False
    self.assertFalse(self.tick())
    def pending():
      return self.lease.wake_pending(self.sm, self.provider, True, self.now, self.now + self.boot_offset)

    self.assertTrue(pending())
    manager = self.sm['managerState']
    manager.pv5ParkTelemetryOnly = False
    manager.processes = [NS(name=n, running=False, shouldBeRunning=False) for n in ('card', 'controlsd', 'selfdrived')]
    self.assertTrue(pending())  # missing IsOnroad
    self.params['IsOnroad'] = True
    self.assertTrue(pending())
    self.params['IsOnroad'] = False
    self.sm.logMonoTime['managerState'] = entry
    self.assertTrue(pending())
    self.sm.logMonoTime['managerState'] = self.now
    for process in manager.processes:
      process.running = True
      self.assertTrue(pending())
      process.running = False
    last = manager.processes.pop()
    self.assertTrue(pending())
    manager.processes.append(last)
    boot = self.now + self.boot_offset
    self.sm.logMonoTime['pandaStates'] = self.lease.teardown_boot
    self.assertTrue(pending())
    self.sm.logMonoTime['pandaStates'] = boot - dashcam.FRESH_NS
    self.assertTrue(pending())
    self.sm.logMonoTime['pandaStates'] = boot + 1
    self.assertTrue(pending())
    self.sm.logMonoTime['pandaStates'] = boot
    self.sm.valid['pandaStates'] = False
    self.assertTrue(pending())
    self.sm.valid['pandaStates'] = True
    self.panda.safetyModel = 'silent'
    self.assertTrue(pending())
    self.panda.safetyModel = 'noOutput'
    self.sm['pandaStates'].append(NS(**(vars(self.panda) | {'safetyModel': 'hyundaiCanfd'})))
    self.assertTrue(pending())
    self.sm['pandaStates'].pop()
    self.assertFalse(pending())
    self.assertFalse(self.lease.active)

  def test_long_park_ack_and_ignition_cycle(self):
    self.enter()
    manager = self.sm['managerState']
    self.params['IsOnroad'] = False
    manager.processes = [NS(name=n, running=False, shouldBeRunning=False) for n in ('card', 'controlsd', 'selfdrived')]
    self.assertFalse(self.lease.wake_pending(self.sm, self.provider, True, self.now, self.now + self.boot_offset))
    self.assertEqual(self.lease.teardown_since, 0)
    self.panda.safetyModel = 'silent'
    self.rx.ready = False
    self.tick()
    self.assertFalse(self.lease.wake_pending(self.sm, self.provider, True, self.now, self.now + self.boot_offset))
    self.setUp()
    self.enter()
    self.assertFalse(self.lease.wake_pending(self.sm, self.provider, False, self.now, self.now + self.boot_offset))
    self.assertFalse(self.lease.wake_pending(self.sm, self.provider, True, self.now, self.now + self.boot_offset))
    self.assertFalse(ParkOffroad().wake_pending(self.sm, self.provider, True, self.now, self.now + self.boot_offset))

  def test_registration_window_withholds_not_yet_deep_handoff_then_requalifies(self):
    self.sm['managerState'].pv5ParkTelemetryOnly = True
    self.rx.ready = True
    self.wake_deadline = self.now + self.boot_offset + MAX_WINDOW_NS
    self.assertFalse(self.tick())
    self.assertIsNone(self.lease.receiver)
    self.now = self.wake_deadline - self.boot_offset
    self.wake_deadline = None
    self.assertTrue(self.tick())

  def test_registration_window_releases_deep_lease_through_wake_pending(self):
    self.enter()
    self.wake_deadline = self.now + self.boot_offset + 10_000_000_000
    # Refresh all ordinary leases on every <=100ms tick. The release must be
    # caused by the registration marker, not by a stale manager/Panda lease.
    for _ in range(7):
      if not self.tick(100_000_000):
        break
      self.assertTrue(self.lease.active)
    self.assertFalse(self.lease.active)
    self.assertTrue(self.rx.closed)
    self.assertTrue(self.lease.wake_pending(self.sm, self.provider, True, self.now, self.now + self.boot_offset))
    # The enrollment marker does not weaken the ordinary teardown acknowledgement.
    self.sm['managerState'].pv5ParkTelemetryOnly = False
    self.sm['managerState'].processes = [NS(name=n, running=False, shouldBeRunning=False)
                                         for n in ('card', 'controlsd', 'selfdrived')]
    self.params['IsOnroad'] = False
    self.sm.logMonoTime['managerState'] = self.now
    self.sm.logMonoTime['pandaStates'] = self.now + self.boot_offset
    self.assertFalse(self.lease.wake_pending(self.sm, self.provider, True, self.now, self.now + self.boot_offset))

  def test_registration_window_expiry_and_stale_deadline_do_not_admit(self):
    self.sm['managerState'].pv5ParkTelemetryOnly = True
    self.rx.ready = True
    self.wake_deadline = self.now + self.boot_offset + MAX_WINDOW_NS + 100_000_001
    self.assertTrue(self.tick())  # Overlong marker is invalid; original qualification applies.

  def test_registration_marker_validation_and_fifo_does_not_block(self):
    import os
    import tempfile
    from pathlib import Path

    now = 9_000_000_000
    with tempfile.TemporaryDirectory() as directory:
      marker = Path(directory) / 'marker'
      marker.write_text(str(now + MAX_WINDOW_NS), encoding='ascii')
      marker.chmod(0o644)
      if hasattr(os, 'O_NOFOLLOW') and marker.stat().st_uid == 0:
        self.assertEqual(registration_deadline(now, str(marker)), now + MAX_WINDOW_NS)
      else:
        self.assertIsNone(registration_deadline(now, str(marker)))
      self.assertIsNone(registration_deadline(now + MAX_WINDOW_NS, str(marker)))
      fifo = Path(directory) / 'fifo'
      if hasattr(os, 'mkfifo'):
        os.mkfifo(fifo)
        self.assertIsNone(registration_deadline(now, str(fifo)))
        link = Path(directory) / 'link'
        link.symlink_to(marker)
        self.assertIsNone(registration_deadline(now, str(link)))
        alias = Path(directory) / 'alias'
        os.link(marker, alias)
        self.assertIsNone(registration_deadline(now, str(marker)))

  def test_registration_keeps_engagement_block_and_releases_the_manager_request(self):
    request = dashcam.ParkedDashcamRequest()
    for now in range(self.now - 600_000_000_000, self.now, 100_000_000):
      self.assertFalse(request.update(True, now, standby=True, stationary=True))
    self.assertFalse(request.update(True, self.now - 1, standby=True, stationary=True))
    self.assertTrue(request.update(True, self.now, standby=True, stationary=True))
    clock = NS(CLOCK_BOOTTIME=7, clock_gettime_ns=lambda _: self.now + self.boot_offset)
    with patch.object(dashcam, 'time', clock):
      for deadline, expected in ((0, True), (self.now + self.boot_offset + MAX_WINDOW_NS, False), (0, True)):
        with self.subTest(deadline=deadline):
          request.publish_state(self.adm['selfdriveState'], deadline)
          self.assertEqual(dashcam.recording_requested(self.adm, self.now), expected)
          self.assertTrue(self.adm['selfdriveState'].parkedDashcamBlocking)
          self.assertTrue(request.block_engagement(False, 0, 0, False))
    self.now += 10_000_000
    self.assertFalse(request.update(False, self.now))
    request.publish_state(self.adm['selfdriveState'], 0)
    self.assertFalse(self.adm['selfdriveState'].parkedDashcamRequested)
    self.assertTrue(self.adm['selfdriveState'].parkedDashcamBlocking)
    self.assertEqual(self.adm['selfdriveState'].pv5ParkedResumeMonoTime, self.now)
