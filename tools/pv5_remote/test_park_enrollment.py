"""Offline registration-only tests. No device, network or service dependencies."""
from contextlib import contextmanager, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from tools.pv5_remote import park_enrollment as app
from tools.pv5_remote import conditional_remote as guard
from tools.pv5_remote import register_park as reg
from tools.pv5_remote.test_remote import parked


class Enrollment(unittest.TestCase):
  def setUp(self):
    self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
    self.root = self.home / 'park'
    self.root.mkdir()
    (self.home / 'state').mkdir()
    self.home_data = self.home / 'state/tailscaled.state'
    self.home_data.write_bytes(b'home')
    self.wake = self.home / 'wake'
    self.node = {'BackendState': 'Running', 'Self': {'ID': 'node-park', 'TailscaleIPs': ['100.102.103.104']}}
    self.events, self.closed = [], []
    self.now = 10.
    self.mode = 'ok'
    self.calls = []
    for binary in guard.BINARY_SHA:
      (self.home / binary).write_bytes(b'fixture')
    digest = hashlib.sha256(b'fixture').hexdigest()
    for key, value in {
      'ENROLLED_ROOT': self.home, 'ROOT': self.root, 'BIN': self.home, 'RUNTIME': self.home / 'runtime',
      'BINARY_SHA': dict.fromkeys(guard.BINARY_SHA, digest), 'SOCKET': 'original',
      'protected': Mock(), 'run': Mock(return_value=b'inactive'), 'owned_daemon_socket': Mock(),
      'Source': Mock(return_value=Mock(read=self.samples)),
    }.items():
      self.enterContext(patch.object(guard, key, value))
    for key in ('install', 'bridge', 'runtime_unit', 'enable_home', 'kernel_resource_support', 'exchange'):
      self.enterContext(patch.object(guard, key, side_effect=AssertionError(key)))
    self.enterContext(patch.object(reg, 'WAKE', self.wake))
    self.enterContext(patch.object(reg, 'inspect_wake', return_value=False))
    self.enterContext(patch.object(reg, 'create_wake', return_value=(reg.MAX_NS, 'owner')))
    self.enterContext(patch.object(reg, 'remove_owned_wake'))
    self.enterContext(patch.object(reg, 'boot_ns', side_effect=lambda: int(self.now * 1e9)))
    self.enterContext(patch.object(app.time, 'monotonic', side_effect=lambda: self.now))
    self.enterContext(patch.object(app.time, 'sleep', side_effect=self.advance))
    self.enterContext(patch.object(app, '_child', self.child))
    self.enterContext(redirect_stdout(io.StringIO()))

  def advance(self, dt):
    self.now += dt

  def samples(self):
    sample = parked(self.now)
    if self.events and self.mode == 'drive':
      sample['carState']['gear'] = 'drive'
    if 'up' in self.events:
      if self.mode == 'engaged':
        sample['carControl']['lat'] = True
      if self.mode == 'stale':
        sample['pandaStates']['stamp'] -= 1.
      if self.mode == 'gap':
        self.now += 0.3
    if self.mode == 'no_panda':
      sample['pandaStates']['board_count'] = 0
    return sample

  @contextmanager
  def child(self, argv, **kwargs):
    self.calls.append(argv)
    daemon = Path(argv[0]).name == 'tailscaled'
    op = 'daemon' if daemon else argv[2]
    self.events.append(op)
    process = Mock(pid=521, returncode=0)
    if daemon:
      self.assertGreaterEqual(self.now, 12.)
      self.staged = Path(next(arg.split('=', 1)[1] for arg in argv if arg.startswith('--statedir=')))
      self.assertEqual(list(self.staged.iterdir()), [])
      (self.staged / 'tailscaled.state').write_bytes(b'new')
      process.poll.return_value = 1 if self.mode == 'dead' else None
    elif op == 'up':
      process.poll.side_effect = [None, 0] if self.mode != 'timeout' else None
      process.poll.return_value = None
      if self.mode == 'failed':
        process.returncode = 1
    elif op == 'status':
      process.communicate.return_value = (json.dumps(self.node).encode(), None)
    else:
      self.fail('unexpected remote command')
    try:
      yield process
    finally:
      self.closed.append(op)

  def test_fresh_node_reusable_no_service_no_home_changes(self):
    app._run(100_000_000_000)
    self.assertEqual(self.events, ['daemon', 'up', 'status'])
    self.assertEqual(self.closed, ['up', 'status', 'daemon'])
    self.assertIn('--tun=userspace-networking', self.calls[0])
    self.assertIn('--ssh=false', self.calls[1])
    self.assertIn('--peers=false', self.calls[2])
    self.assertIn('--accept-dns=false', self.calls[1])
    self.assertIn('--accept-routes=false', self.calls[1])
    self.assertEqual(guard.SOCKET, 'original')
    for args in self.calls:
      self.assertNotIn('serve', args)
      self.assertIn(next(a for a in self.calls[0] if a.startswith('--socket=')), args)
    guard.run.assert_called_once_with(['systemctl', 'show', guard.PARK_UNIT, '-p', 'ActiveState', '--value'])
    guard.owned_daemon_socket.assert_called_with(521)
    state = guard.park_state(create=True)
    self.assertEqual((state / 'tailscaled.state').read_bytes(), b'new')
    guard.park_node(self.node, {'trial': True})
    self.assertEqual(self.home_data.read_bytes(), b'home')
    self.assertEqual({p.name for p in self.root.iterdir()},
                     {'state', 'conditional_state_dir.json', 'conditional_park_node.json'})
    with self.assertRaisesRegex(ValueError, 'park_setup_already_present'):
      app._run(100_000_000_000)
    self.assertEqual(len(self.calls), 3)
    reg.remove_owned_wake.assert_called_once_with(self.wake, 'owner')

  def test_preexisting_state_is_never_booted(self):
    state = guard.park_state(create=True)
    (state / 'tailscaled.state').write_bytes(b'existing serve mapping')
    with self.assertRaisesRegex(ValueError, 'park_state_already_present'):
      app._run(100_000_000_000)
    self.assertEqual((state / 'tailscaled.state').read_bytes(), b'existing serve mapping')
    self.assertFalse(self.calls)

  def test_existing_or_interrupted_session_and_bad_binary(self):
    guard.run.return_value = b'active'
    with self.assertRaisesRegex(ValueError, 'park_setup_already_present'):
      app._run(100_000_000_000)
    guard.run.return_value = b'inactive'
    (self.home / 'tailscaled').write_bytes(b'wrong')
    with self.assertRaisesRegex(ValueError, 'enrolled_binary_identity'):
      app._run(100_000_000_000)
    (self.root / '.enroll-interrupted').mkdir()
    with self.assertRaisesRegex(ValueError, 'recovery_required'):
      app._run(100_000_000_000)
    self.assertFalse(self.events)

  def test_no_board_never_starts_daemon(self):
    self.mode = 'no_panda'
    with self.assertRaises(TimeoutError):
      app._run(14_000_000_000)
    self.assertFalse(self.events)
    reg.remove_owned_wake.assert_called_once()

  def test_park_lost_or_daemon_error_stops_children_without_enable(self):
    for mode in ('drive', 'engaged', 'stale', 'gap', 'timeout', 'failed', 'dead'):
      with self.subTest(mode=mode):
        self.now, self.mode = 10., mode
        self.events.clear()
        self.closed.clear()
        with self.assertRaises((RuntimeError, TimeoutError)):
          app._run(14_000_000_000)
        self.assertEqual(self.closed[-1], 'daemon')
        self.assertNotIn('status', self.events)
        self.assertFalse((self.root / 'conditional_park_node.json').exists())
        self.assertEqual(self.home_data.read_bytes(), b'home')
        self.assertEqual(guard.SOCKET, 'original')
        reg.remove_owned_wake.assert_called_once()
        reg.remove_owned_wake.reset_mock()

  def test_verified_interpreter_uses_both_locks(self):
    locks = []

    @contextmanager
    def lock(path=reg.LOCK):
      locks.append(path)
      try:
        yield
      finally:
        self.assertEqual(locks.pop(), path)

    with (patch.dict(os.environ, {'PV5_REGISTER_EXEC': '1'}, clear=True),
          patch.object(guard, 'check_platform'), patch.object(app, 'qualified_interpreter', return_value=sys.executable),
          patch.object(guard, 'select_park_sidecar'), patch.object(guard, 'sidecar_directory'),
          patch.object(reg, 'registration_lock', lock), patch.object(app, '_run') as run):
      run.side_effect = lambda end: self.assertEqual(locks, [reg.LOCK, self.root / 'conditional_install.lock'])
      self.assertEqual(app.register_only(), 0)
      run.assert_called_once()
      self.assertFalse(locks)

  def test_replay_and_simulation_cannot_enter(self):
    with patch.object(guard, 'check_platform'), patch.object(app, 'qualified_interpreter') as select:
      for env in ('SIMULATION', 'REPLAY', 'OPENPILOT_PREFIX', 'ZMQ'):
        with self.subTest(env=env), patch.dict(os.environ, {env: '1'}, clear=True):
          with self.assertRaisesRegex(ValueError, 'real_local_sources_required'):
            app.register_only()
      select.assert_not_called()

  def test_unconfirmed_login_preserved_no_duplicate(self):
    self.node['BackendState'] = 'NeedsLogin'
    with self.assertRaisesRegex(RuntimeError, 'identity_unconfirmed'):
      app._run(100_000_000_000)
    self.assertFalse((self.root / 'conditional_park_node.json').exists())
    self.assertTrue((self.root / '.enroll-unconfirmed/tailscaled.state').exists())
    with self.assertRaisesRegex(ValueError, 'recovery_required'):
      app._run(100_000_000_000)
    self.assertEqual(self.events.count('up'), 1)

  def test_foreign_socket_no_login(self):
    guard.owned_daemon_socket.side_effect = ValueError('foreign_daemon_socket')
    with self.assertRaisesRegex(ValueError, 'foreign_daemon_socket'):
      app._run(100_000_000_000)
    self.assertEqual(self.events, ['daemon'])
    self.assertEqual(self.closed, ['daemon'])
    reg.remove_owned_wake.assert_called_once()

  def test_local_interpreter_selection_and_clean_reexec(self):
    with (patch.object(guard, 'check_platform'), patch.object(app, 'qualified_interpreter', return_value='/fixture/python'),
          patch.dict(os.environ, {}, clear=True), patch.object(os, 'chdir'),
          patch.object(os, 'execve', side_effect=OSError('reexec')) as execute):
      with self.assertRaisesRegex(OSError, 'reexec'):
        app.register_only()
      self.assertEqual(execute.call_args.args[1][-1], '--register-only')
      self.assertNotIn('SSH_CONNECTION', execute.call_args.args[2])
      with patch.dict(os.environ, {'PV5_REGISTER_EXEC': '1'}), self.assertRaisesRegex(RuntimeError, 'interpreter_mismatch'):
        app.register_only()


class ChildCleanup(unittest.TestCase):
  def test_kill_owned_child_on_interruption(self):
    with patch.object(subprocess, 'Popen') as spawn:
      proc = spawn.return_value
      proc.stdout = None
      proc.poll.return_value = None
      with self.assertRaises(KeyboardInterrupt), app._child(['fixture']):
        raise KeyboardInterrupt
      proc.kill.assert_called_once()
      proc.wait.assert_called()
      self.assertEqual(spawn.call_args.args[0][0], sys.executable)
      self.assertNotIn('SSH_AUTH_SOCK', spawn.call_args.kwargs['env'])
