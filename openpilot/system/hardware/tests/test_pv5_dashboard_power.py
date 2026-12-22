from itertools import product
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from openpilot.system.hardware.pv5_park_cpu import (
  PARK_QUIET_PROCESSES,
  apply_park_cpu_mode,
  park_camera_ready,
  park_workers_stopped,
)


class TestDashboardPower(unittest.TestCase):
  def setUp(self):
    self.hardware = Mock()
    self.hardware.park_cores.supported.return_value = True
    self.hardware.park_cores.available.return_value = True
    self.hardware.offline_park_cores.return_value = True
    self.hardware.resume_park_cores.return_value = True

  def test_cold_entry_is_idempotent(self):
    mode = apply_park_cpu_mode(self.hardware, 'normal', 'idle')
    self.assertEqual(mode, 'idle')
    self.assertEqual(apply_park_cpu_mode(self.hardware, mode, 'idle'), 'idle')
    self.hardware.offline_park_cores.assert_called_once_with()
    self.hardware.resume_park_cores.assert_not_called()

  def test_unsupported_topology_falls_back_without_writes(self):
    self.hardware.park_cores.supported.return_value = False
    self.assertEqual(apply_park_cpu_mode(self.hardware, 'normal', 'idle'), 'idle_fallback')
    self.hardware.offline_park_cores.assert_not_called()
    self.hardware.resume_park_cores.assert_not_called()

  def test_known_cluster_partly_offline_already_must_recover(self):
    self.hardware.park_cores.available.return_value = False
    self.hardware.resume_park_cores.return_value = False
    self.assertEqual(apply_park_cpu_mode(self.hardware, 'normal', 'idle'), 'restore')
    self.hardware.offline_park_cores.assert_not_called()
    self.hardware.resume_park_cores.assert_called_once_with()

  def test_entry_failure_restores_normal_policy_without_retrying_idle(self):
    self.hardware.offline_park_cores.side_effect = PermissionError()
    mode = apply_park_cpu_mode(self.hardware, 'normal', 'idle')
    self.assertEqual(mode, 'idle_fallback')
    self.assertEqual(apply_park_cpu_mode(self.hardware, mode, 'idle'), 'idle_fallback')
    self.hardware.offline_park_cores.assert_called_once_with()
    self.hardware.resume_park_cores.assert_called_once_with()

  def test_restore_failure_blocks_normal_until_verified(self):
    self.hardware.resume_park_cores.side_effect = [False, OSError(), True]
    mode = 'idle'
    for expected in ('restore', 'restore', 'normal'):
      mode = apply_park_cpu_mode(self.hardware, mode, 'normal')
      self.assertEqual(mode, expected)
    self.hardware.offline_park_cores.assert_not_called()
    self.assertEqual(self.hardware.resume_park_cores.call_count, 3)

  def test_incomplete_entry_rollback_stays_in_restore(self):
    self.hardware.offline_park_cores.return_value = False
    self.hardware.resume_park_cores.side_effect = [False, True]
    mode = apply_park_cpu_mode(self.hardware, 'normal', 'idle')
    self.assertEqual(mode, 'restore')
    self.assertEqual(apply_park_cpu_mode(self.hardware, mode, 'idle'), 'idle_fallback')
    self.hardware.offline_park_cores.assert_called_once_with()


class TestDashboardAttestations(unittest.TestCase):
  def setUp(self):
    self.processes = {name: SimpleNamespace(name=name, running=False, shouldBeRunning=False)
                      for name in PARK_QUIET_PROCESSES}
    self.manager = SimpleNamespace(pv5ParkTelemetryOnly=False, processes=list(self.processes.values()))

  def test_complete_exit_report_ignores_unrelated_live_process(self):
    self.manager.processes.append(SimpleNamespace(name='ui', running=True, shouldBeRunning=True))
    self.assertTrue(park_workers_stopped(self.manager))

  def test_missing_worker_or_duplicate_cannot_attest_exit(self):
    self.manager.processes.append(self.processes['modeld'])
    self.assertFalse(park_workers_stopped(self.manager))
    self.manager.processes.remove(self.processes['camerad'])
    self.assertFalse(park_workers_stopped(self.manager))

  def test_running_or_requested_worker_blocks_exit(self):
    for field in ('running', 'shouldBeRunning'):
      with self.subTest(field=field):
        setattr(self.processes['camerad'], field, True)
        self.assertFalse(park_workers_stopped(self.manager))
        setattr(self.processes['camerad'], field, False)

  def test_telemetry_only_does_not_attest_deep_park(self):
    self.manager.pv5ParkTelemetryOnly = True
    self.assertFalse(park_workers_stopped(self.manager))

  def test_camera_readiness_requires_park_and_verified_normal_mode(self):
    for supported, parked, lens, mode in product(
      (False, True), (False, True), (None, 'road', 'wide', 'driver'),
      ('normal', 'save', 'idle', 'idle_fallback', 'restore'),
    ):
      with self.subTest(supported=supported, parked=parked, lens=lens, mode=mode):
        expected = parked and mode == 'normal' and (not supported or lens is not None)
        self.assertEqual(park_camera_ready(supported, parked, lens, mode), expected)
