import os
import json
from pathlib import Path
import subprocess
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch

from tools.pv5_remote import register_park as registration


class ParkRegistrationWakeTests(unittest.TestCase):
  @unittest.skipUnless(sys.platform == 'linux', 'wake file ownership contract is Linux-specific')
  def test_wake_is_root_owned_regular_0644_and_deadline_is_capped(self):
    with tempfile.TemporaryDirectory() as directory, patch.object(registration, 'is_root', return_value=True):
      path = Path(directory) / 'wake'
      now = 123_000_000_000
      expiry, identity = registration.create_wake(path, now_ns=now, owner_uid=os.geteuid())
      info = path.lstat()
      self.assertEqual(path.read_bytes(), f'{expiry}\n'.encode('ascii'))
      self.assertEqual(expiry, now + registration.MAX_NS)
      self.assertEqual(info.st_uid, os.geteuid())
      self.assertEqual(stat.S_IMODE(info.st_mode), 0o644)
      self.assertTrue(stat.S_ISREG(info.st_mode))
      self.assertEqual(identity, (info.st_dev, info.st_ino))

  @unittest.skipUnless(sys.platform == 'linux', 'O_NOFOLLOW wake creation is Linux-specific')
  def test_existing_file_or_symlink_is_never_overwritten(self):
    with tempfile.TemporaryDirectory() as directory, patch.object(registration, 'is_root', return_value=True):
      path = Path(directory) / 'wake'
      path.write_text('existing')
      with self.assertRaises(FileExistsError):
        registration.create_wake(path, now_ns=1, owner_uid=os.geteuid())
      self.assertEqual(path.read_text(), 'existing')
      target = Path(directory) / 'target'
      target.write_text('target')
      link = Path(directory) / 'link'
      link.symlink_to(target)
      with self.assertRaises(FileExistsError):
        registration.create_wake(link, now_ns=1, owner_uid=os.geteuid())
      self.assertEqual(target.read_text(), 'target')

  @unittest.skipUnless(sys.platform == 'linux', 'wake file ownership contract is Linux-specific')
  def test_rejects_expiry_outside_single_900_second_window(self):
    with tempfile.TemporaryDirectory() as directory, patch.object(registration, 'is_root', return_value=True):
      path = Path(directory) / 'wake'
      with self.assertRaises(ValueError):
        registration.create_wake(path, now_ns=100, expiry_ns=99, owner_uid=os.geteuid())
      with self.assertRaises(ValueError):
        registration.create_wake(path, now_ns=100, expiry_ns=101 + registration.MAX_NS, owner_uid=os.geteuid())
      self.assertFalse(path.exists())

  @unittest.skipUnless(sys.platform == 'linux', 'wake file ownership contract is Linux-specific')
  def test_cleanup_only_removes_exact_file_created_by_run(self):
    with tempfile.TemporaryDirectory() as directory, patch.object(registration, 'is_root', return_value=True):
      path = Path(directory) / 'wake'
      _, identity = registration.create_wake(path, now_ns=1, owner_uid=os.geteuid())
      registration.remove_owned_wake(path, (-1, -1))
      self.assertTrue(path.exists())
      registration.remove_owned_wake(path, identity)
      self.assertFalse(path.exists())

  @unittest.skipUnless(sys.platform == 'linux', 'wake file ownership contract is Linux-specific')
  def test_live_wake_blocks_and_expired_regular_wake_is_reclaimed(self):
    with tempfile.TemporaryDirectory() as directory, patch.object(registration, 'is_root', return_value=True):
      path = Path(directory) / 'wake'
      owner = os.geteuid()
      expiry, _ = registration.create_wake(path, now_ns=100, owner_uid=owner)
      with self.assertRaisesRegex(RuntimeError, 'registration_already_active'):
        registration.inspect_wake(path, now_ns=expiry - 1, owner_uid=owner)
      self.assertTrue(registration.inspect_wake(path, now_ns=expiry, owner_uid=owner))
      self.assertFalse(path.exists())

  @unittest.skipUnless(sys.platform == 'linux', 'lock uses Linux flock and root-owned /run')
  def test_local_registration_lock_rejects_second_holder(self):
    with tempfile.TemporaryDirectory() as directory, patch.object(registration, 'is_root', return_value=True):
      lock = Path(directory) / 'lock'
      with registration.registration_lock(lock, owner_uid=os.geteuid()):
        with self.assertRaisesRegex(RuntimeError, 'registration_already_running'):
          with registration.registration_lock(lock, owner_uid=os.geteuid()):
            self.fail('second lock unexpectedly acquired')

  def test_ssh_environment_is_rejected(self):
    with patch.dict(os.environ, {'SSH_CONNECTION': '1'}, clear=True):
      with self.assertRaisesRegex(PermissionError, 'local_terminal_required'):
        registration.reject_remote_invocation()

  @unittest.skipUnless(sys.platform == 'linux', 'owned Unix socket check is Linux-specific')
  def test_socket_wait_requires_root_owned_socket_and_responsive_daemon(self):
    with tempfile.TemporaryDirectory() as directory:
      runtime = Path(directory) / 'run'
      runtime.mkdir()
      socket_path = runtime / 'tailscaled.sock'
      import socket
      server = socket.socket(socket.AF_UNIX)
      server.bind(str(socket_path))
      try:
        for state, code in (('Stopped', 0), ('NeedsLogin', 1), ('Running', 0)):
          response = json.dumps({'BackendState': state}).encode()
          with self.subTest(state=state), patch.object(registration, 'RUNTIME', runtime), \
               patch.object(registration, 'remaining', return_value=5), \
               patch.object(registration.subprocess, 'run', side_effect=[
                 subprocess.CompletedProcess([], 0, stdout=b'active\n'),
                 subprocess.CompletedProcess([], code, stdout=response, stderr=b''),
               ]) as run:
            registration.await_socket(10, owner_uid=os.geteuid())
            self.assertIn('--peers=false', run.call_args_list[1].args[0])
      finally:
        server.close()

  def test_registration_sequence_uses_one_guard_and_cleans_wake_on_finish(self):
    events, calls = [], []
    deadline = 900_000_000_000

    def runner(argv, end, **kwargs):
      calls.append((argv, end, kwargs))
      events.append(('command', argv[-1]))

    def create(**kwargs):
      self.assertEqual(kwargs['expiry_ns'], deadline)
      events.append(('wake_create',))
      return deadline, 'wake-inode'

    def socket_wait(end):
      events.append(('socket_ready',))

    def stopped_wait(end):
      events.append(('trial_stopped',))

    def finish(end, digest):
      events.append(('finish', digest))

    def remove(path, identity):
      events.append(('wake_remove', identity))

    with patch.object(registration, 'boot_ns', return_value=1_000_000_000):
      registration.run_sequence(deadline, runner=runner, socket_wait=socket_wait,
                                stopped_wait=stopped_wait, finish=finish,
                                wake_create=create, wake_remove=remove)
    self.assertEqual([event[0] for event in events], [
      'command', 'wake_create', 'socket_ready', 'command', 'command',
      'trial_stopped', 'finish', 'wake_remove',
    ])
    guard_calls = [entry for entry in calls if entry[0][1].endswith('conditional_remote.py')]
    self.assertEqual(len(guard_calls), 1)
    self.assertEqual(guard_calls[0][0][0], sys.executable)
    self.assertEqual(guard_calls[0][2]['cwd'], registration.OPENPILOT)
    self.assertEqual(guard_calls[0][2]['env']['PYTHONPATH'], '/data/openpilot/pydeps:/data/openpilot')
    self.assertEqual(calls[0][0], guard_calls[0][0])
    self.assertEqual(events[-1], ('wake_remove', 'wake-inode'))

  def test_socket_failure_prevents_tailscale_login_and_cleans_wake(self):
    events, calls = [], []
    deadline = 900_000_000_000

    def runner(argv, end, **kwargs):
      calls.append(argv)

    def fail_socket(_):
      raise TimeoutError('not_ready')

    with patch.object(registration, 'boot_ns', return_value=1_000_000_000):
      with self.assertRaisesRegex(TimeoutError, 'not_ready'):
        registration.run_sequence(
          deadline, runner=runner, socket_wait=fail_socket,
          wake_create=lambda **kwargs: (deadline, 'id'),
          wake_remove=lambda path, identity: events.append(('removed', identity)),
        )
    self.assertEqual(len(calls), 1)  # Installer only; no `tailscale up` request.
    self.assertEqual(events, [('removed', 'id')])


class ParkRegistrationFinishTests(unittest.TestCase):
  @staticmethod
  def result(code, value):
    import json
    return type('Completed', (), {'returncode': code, 'stdout': json.dumps(value).encode(), 'stderr': b''})()

  def test_pending_pc_receipt_retries_once_then_accepts_verified_local_finish(self):
    responses = [
      self.result(1, {'success': False, 'stage': 'home_enable', 'reason': 'pc_bootstrap_refused'}),
      self.result(0, {'park_auto_qualified': True, 'local_trial_pid_audit_passed': True, 'boot_enabled': True}),
    ]
    sleeps, commands = [], []

    def runner(command, **kwargs):
      commands.append(command)
      return responses.pop(0)

    with patch.object(registration, 'guard_command', return_value=(['python', 'guard', '--enable-park-sidecar'], {})), \
         patch.object(registration, 'boot_ns', return_value=1_000_000_000):
      registration.finish_enable(901_000_000_000, 'digest', runner=runner, sleep=sleeps.append)
    self.assertEqual(len(commands), 2)
    self.assertEqual(sleeps, [1])

  def test_denial_or_mismatched_response_is_never_retried(self):
    failures = [
      {'success': False, 'stage': 'home_enable', 'reason': 'matching_actual_device_qualification_required'},
      {'success': True, 'stage': 'home_enable', 'reason': 'pc_bootstrap_refused'},
    ]
    for response in failures:
      calls = []

      def runner(command, **kwargs):
        calls.append(command)
        return self.result(1, response)

      with self.subTest(response=response), \
           patch.object(registration, 'guard_command', return_value=(['python', 'guard', '--enable-park-sidecar'], {})), \
           patch.object(registration, 'boot_ns', return_value=1_000_000_000):
        with self.assertRaises(RuntimeError):
          registration.finish_enable(901_000_000_000, 'digest', runner=runner, sleep=lambda _: None)
      self.assertEqual(len(calls), 1)

  def test_zero_status_requires_all_local_enable_receipts(self):
    calls = []

    def runner(command, **kwargs):
      calls.append(command)
      return self.result(0, {'park_auto_qualified': True, 'local_trial_pid_audit_passed': True})

    with patch.object(registration, 'guard_command', return_value=(['python', 'guard', '--enable-park-sidecar'], {})), \
         patch.object(registration, 'boot_ns', return_value=1_000_000_000):
      with self.assertRaisesRegex(RuntimeError, 'success_mismatch'):
        registration.finish_enable(901_000_000_000, 'digest', runner=runner)
    self.assertEqual(len(calls), 1)

  def test_timeout_is_not_retried(self):
    calls = []

    def runner(command, **kwargs):
      calls.append(command)
      raise subprocess.TimeoutExpired(command, 1)

    with patch.object(registration, 'guard_command', return_value=(['python', 'guard', '--enable-park-sidecar'], {})), \
         patch.object(registration, 'boot_ns', return_value=1_000_000_000):
      with self.assertRaisesRegex(TimeoutError, 'local_finish'):
        registration.finish_enable(901_000_000_000, 'digest', runner=runner)
    self.assertEqual(len(calls), 1)

  def test_receipt_wait_expires_if_one_guard_attempt_spans_the_retry_window(self):
    clock = [1_000_000_000]
    def refused(*args, **kwargs):
      clock[0] += 125_000_000_000
      return self.result(1, {'success': False, 'stage': 'home_enable', 'reason': 'pc_bootstrap_refused'})

    with patch.object(registration, 'guard_command', return_value=(['guard'], {})), \
         patch.object(registration, 'boot_ns', side_effect=lambda: clock[0]):
      with self.assertRaises(TimeoutError):
        registration.finish_enable(901_000_000_000, 'digest', runner=refused,
                                   sleep=lambda _: self.fail('retry window already expired'))


if __name__ == '__main__':
  unittest.main()
