"""Offline registration-only tests. No device, network or service dependencies."""
from contextlib import contextmanager, nullcontext, redirect_stdout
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
from tools.pv5_remote.test_remote import home, parked


class Enrollment(unittest.TestCase):
  def setUp(self):
    self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
    self.root = self.home / 'park'
    self.root.mkdir()
    (self.home / 'state').mkdir()
    self.home_data = self.home / 'state/tailscaled.state'
    self.home_data.write_bytes(b'home')
    self.marker = self.home / 'registered'
    self.enterContext(patch.object(app.menu, 'REGISTRATION_MARKER', self.marker))
    self.enterContext(patch.object(app.menu, 'MARKER', self.home / 'home-qualified'))
    self.enterContext(patch.object(app.menu, 'PARK_MARKER', self.home / 'park-qualified'))
    self.wake = self.home / 'wake'
    self.node = {'BackendState': 'Running', 'Self': {'ID': 'node-park', 'TailscaleIPs': ['100.102.103.104']}}
    self.events, self.closed = [], []
    self.now = 10.
    self.mode = 'ok'
    self.calls = []
    for binary in guard.BINARY_SHA:
      (self.home / binary).write_bytes(b'fixture')
    digest = hashlib.sha256(b'fixture').hexdigest()
    self.active, self.loaded = b'inactive', b'not-found'

    def service(args):
      self.assertEqual(args[:4], ['systemctl', 'show', guard.PARK_UNIT, '-p'])
      self.assertEqual(args[5:], ['--value'])
      return {'ActiveState': self.active, 'LoadState': self.loaded}[args[4]]

    for key, value in {
      'PARK_SIDECAR': True, 'ENROLLED_ROOT': self.home, 'ROOT': self.root, 'BIN': self.home, 'RUNTIME': self.home / 'runtime',
      'BINARY_SHA': dict.fromkeys(guard.BINARY_SHA, digest), 'SOCKET': 'original',
      'protected': Mock(), 'run': Mock(side_effect=service), 'RUNTIME_UNITS': self.home / 'units', 'owned_daemon_socket': Mock(),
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
    if self.mode.startswith('home') and not (self.mode == 'home_to_park' and 'up' in self.events):
      sample = home(self.now)
      if self.mode in ('home_no_board', 'home_started_no_board'):
        sample['pandaStates']['board_count'] = 0
      if self.mode in ('home_started', 'home_started_no_board'):
        sample['deviceState']['started'] = True
      if self.mode == 'home_unknown_harness':
        sample['pandaStates']['disconnected'] = False
      if self.mode == 'home_producer_stopped':
        sample['managerState']['processes']['pandad'] = [False, True]
      if self.mode == 'home_stale' or (self.mode == 'home_loses_freshness' and 'up' in self.events):
        sample['pandaStates']['stamp'] -= 1.
      return sample
    if self.mode == 'park_to_home' and 'up' in self.events:
      return home(self.now)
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
    self.assertEqual([call.args[0][4] for call in guard.run.call_args_list].count('LoadState'), 2)
    guard.owned_daemon_socket.assert_called_with(521)
    state = guard.park_state(create=True)
    self.assertEqual((state / 'tailscaled.state').read_bytes(), b'new')
    guard.park_node(self.node, {'trial': True})
    self.assertEqual(self.home_data.read_bytes(), b'home')
    self.assertEqual({p.name for p in self.root.iterdir()},
                     {'state', 'conditional_state_dir.json', 'conditional_park_node.json'})
    app._run(100_000_000_000)
    app._refresh_web_marker()
    self.assertEqual(self.marker.read_bytes(), b'')
    self.assertFalse(app.menu.qualified())
    self.assertIn('already saved locally', sys.stdout.getvalue())
    self.assertEqual(len(self.calls), 3)
    reg.remove_owned_wake.assert_called_once_with(self.wake, 'owner')

  def test_preexisting_state_is_never_booted(self):
    state = guard.park_state(create=True)
    (state / 'tailscaled.state').write_bytes(b'existing serve mapping')
    self.assert_separate_registration()
    self.assertEqual((state / 'tailscaled.state').read_bytes(), b'existing serve mapping')

  def test_interrupted_session_and_bad_binary(self):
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

  def test_home_offroad_without_panda_registers_park_node(self):
    self.mode = 'home_no_board'
    app._run(100_000_000_000)
    self.assertEqual(self.events, ['daemon', 'up', 'status'])
    self.assertEqual(self.closed, ['up', 'status', 'daemon'])
    self.assertIn('--ssh=false', self.calls[1])
    self.assertEqual((guard.park_state() / 'tailscaled.state').read_bytes(), b'new')
    self.assertEqual(self.home_data.read_bytes(), b'home')

  def test_started_detached_home_uses_private_socket_with_enrolled_home(self):
    self.mode = 'home_started'
    home_files = {
      self.home_data: b'home',
      self.home / 'conditional_modes.json': guard.encode({'qualified_modes': ['detached_home'],
                                                          'resource_policy': guard.HOME_POLICY}),
      self.home / 'home-active.sock': b'active Home socket fixture',
    }
    for path, content in home_files.items():
      path.write_bytes(content)
    app._run(100_000_000_000)
    self.assertEqual(self.events, ['daemon', 'up', 'status'])
    self.assertEqual(self.closed, ['up', 'status', 'daemon'])
    socket = next(arg for arg in self.calls[0] if arg.startswith('--socket='))
    self.assertIn('pv5-enroll-', socket)
    self.assertTrue(all(socket in argv for argv in self.calls))
    self.assert_files_unchanged(home_files)

  def test_unqualified_home_never_starts_daemon(self):
    for mode in ('home_started_no_board', 'home_unknown_harness', 'home_producer_stopped', 'home_stale'):
      with self.subTest(mode=mode):
        self.now, self.mode = 10., mode
        with self.assertRaises(TimeoutError):
          app._run(14_000_000_000)
        self.assertFalse(self.events)

  def test_park_lost_or_daemon_error_stops_children_without_enable(self):
    for mode in ('drive', 'engaged', 'stale', 'gap', 'timeout', 'failed', 'dead',
                 'home_to_park', 'park_to_home', 'home_loses_freshness'):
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

  @unittest.skipUnless(hasattr(os, 'geteuid') and os.geteuid() == 0, 'root-owned marker')
  def test_boot_recovers_old_enrollment_without_ssh_or_login(self):
    app._run(100_000_000_000)
    self.assertFalse(self.marker.exists())
    self.events.clear()
    guard.run.reset_mock()
    with (patch.object(guard, 'check_platform'), patch.object(guard, 'select_park_sidecar'),
          patch.object(reg, 'registration_lock', return_value=nullcontext())):
      app.refresh_after_boot()
      self.assertTrue(app.menu.registered())
      self.assertFalse(app.menu.qualified())
      self.assertEqual(self.marker.read_bytes(), b'')
      (self.root / 'conditional_state_dir.json').write_bytes(b'[]')
      app.refresh_after_boot()
      self.assertFalse(app.menu.registered())
    self.assertFalse(self.events)
    guard.run.assert_not_called()

  def test_boot_does_not_create_missing_park_profile(self):
    self.root.rmdir()
    self.marker.touch()
    with (patch.object(guard, 'check_platform'), patch.object(guard, 'select_park_sidecar'),
          patch.object(reg, 'registration_lock', side_effect=AssertionError('unexpected lock'))):
      app.refresh_after_boot()
    self.assertFalse(self.marker.exists())
    self.assertFalse(self.root.exists())
    self.assertFalse(self.events)

  def test_separate_profile_publishes_only_the_web_receipt(self):
    (self.root / guard.PARK_UNIT).write_bytes(b'legacy unit')
    self.assert_separate_registration()
    app._refresh_web_marker()
    self.assertEqual(self.marker.read_bytes(), b'')
    self.assertFalse(app.menu.qualified())
    (self.root / 'registration-only/state/tailscaled.state').write_bytes(b'')
    with self.assertRaisesRegex(ValueError, 'recovery_required'):
      app._refresh_web_marker()
    self.assertFalse(self.marker.exists())

  @unittest.skipUnless(hasattr(os, 'geteuid') and os.geteuid() == 0, 'root-owned marker')
  def test_untrusted_or_ambiguous_registration_marker_is_rejected(self):
    self.marker.touch(mode=0o644)
    self.assertTrue(app.menu.registered())
    self.marker.chmod(0o666)
    self.assertFalse(app.menu.registered())
    self.marker.chmod(0o644)
    self.marker.write_bytes(b'not-empty')
    self.assertFalse(app.menu.registered())
    self.marker.write_bytes(b'')
    other = self.home / 'other'
    os.link(self.marker, other)
    self.assertFalse(app.menu.registered())
    self.marker.unlink()
    self.marker.symlink_to(other)
    self.assertFalse(app.menu.registered())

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
          patch.object(reg, 'registration_lock', lock), patch.object(app, '_run') as run,
          patch.object(app, '_refresh_web_marker') as refresh):
      expected_locks = [reg.LOCK, self.root / 'conditional_install.lock']
      run.side_effect = lambda end: self.assertEqual(locks, expected_locks)
      refresh.side_effect = lambda: self.assertEqual(locks, expected_locks)
      self.assertEqual(app.register_only(), 0)
      run.assert_called_once()
      refresh.assert_called_once()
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
    self.assertTrue((self.root / '.enroll-unconfirmed/state/tailscaled.state').exists())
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

  def make_inert_trial(self):
    modes = {'qualified_modes': guard.PARK_MODES, 'resource_policy': guard.PARK_POLICY,
             'park_sidecar': True, 'trial': True}
    setup = {
      self.root / 'conditional_modes.json': guard.encode(modes),
      self.root / guard.PARK_UNIT: b'[Unit]\nDescription=Existing park trial\n',
    }
    for path, content in setup.items():
      path.write_bytes(content)
    return setup

  def assert_files_unchanged(self, files):
    for path, content in files.items():
      self.assertEqual(path.read_bytes(), content)

  def test_inactive_trial_files_allow_fresh_registration(self):
    setup = self.make_inert_trial()
    state = guard.park_state(create=True)
    inode = state.stat().st_ino
    app._run(100_000_000_000)
    self.assertEqual(self.events, ['daemon', 'up', 'status'])
    self.assertEqual(self.closed, ['up', 'status', 'daemon'])
    self.assertEqual(guard.park_state().stat().st_ino, inode)
    self.assert_files_unchanged({**setup, self.home_data: b'home'})
    self.assertEqual((guard.park_state() / 'tailscaled.state').read_bytes(), b'new')
    self.assertEqual(json.loads((self.root / 'conditional_park_node.json').read_bytes()),
                     {'id': 'node-park', 'ip': '100.102.103.104'})
    self.assertIn('Park device registered.', sys.stdout.getvalue())

  def test_new_tasks_limited_profile_is_recognized_only_as_an_inactive_trial(self):
    self.make_inert_trial()
    modes = self.root / 'conditional_modes.json'
    cfg = dict(json.loads(modes.read_bytes()), resource_policy=guard.PARK_PIDS_POLICY)
    modes.write_bytes(guard.encode(cfg))
    self.assertTrue(app._can_use_park())
    modes.write_bytes(guard.encode(dict(cfg, trial=False, boot_restore=True)))
    self.assertFalse(app._can_use_park())

  def test_existing_node_without_state_is_never_replaced(self):
    setup = self.make_inert_trial()
    node = self.root / 'conditional_park_node.json'
    node.write_bytes(b'{"id":"node-park","ip":"100.102.103.104"}\n')
    self.assert_separate_registration()
    self.assert_files_unchanged({**setup, node: b'{"id":"node-park","ip":"100.102.103.104"}\n',
                                 self.home_data: b'home'})

  def assert_registration_race_isolated(self, mutate, expected):
    original = app._sign_in

    def concurrent_change(session, staging):
      status = original(session, staging)
      mutate()
      return status

    with patch.object(app, '_sign_in', side_effect=concurrent_change):
      self.assert_separate_registration()
    self.assertEqual(self.closed, ['up', 'status', 'daemon'])
    self.assert_files_unchanged({**expected, self.home_data: b'home'})
    reg.remove_owned_wake.assert_called_once_with(self.wake, 'owner')

  def test_park_activation_during_login_blocks_commit(self):
    setup = self.make_inert_trial()
    self.assert_registration_race_isolated(lambda: setattr(self, 'active', b'active'), setup)
    self.assertFalse((self.root / 'state/tailscaled.state').exists())
    self.assertFalse((self.root / 'conditional_park_node.json').exists())

  def test_park_state_created_during_login_is_never_overwritten(self):
    state = guard.park_state(create=True) / 'tailscaled.state'
    self.assert_registration_race_isolated(lambda: state.write_bytes(b'concurrent state'), {state: b'concurrent state'})
    self.assertFalse((self.root / 'conditional_park_node.json').exists())

  def test_same_node_receipt_created_during_login_blocks_commit(self):
    node = self.root / 'conditional_park_node.json'
    content = b'{"id":"node-park","ip":"100.102.103.104"}\n'
    self.assert_registration_race_isolated(lambda: node.write_bytes(content), {node: content})
    self.assertFalse((self.root / 'state/tailscaled.state').exists())

  def assert_separate_registration(self):
    app._run(100_000_000_000)
    self.assertEqual(guard.ROOT, self.root)
    self.assertEqual(self.events, ['daemon', 'up', 'status'])
    self.assertIn('registered separately', sys.stdout.getvalue())
    self.assertEqual(self.home_data.read_bytes(), b'home')
    with app._identity_root(self.root / 'registration-only'):
      self.assertEqual((guard.park_state() / 'tailscaled.state').read_bytes(), b'new')
      guard.park_node(self.node, {'trial': False, 'park_node': {'id': 'node-park', 'ip': '100.102.103.104'}})
    app._run(100_000_000_000)
    self.assertEqual(len(self.calls), 3)
    self.assertIn('already saved locally', sys.stdout.getvalue())

  def test_unit_only_is_preserved_without_starting_service(self):
    unit = self.root / guard.PARK_UNIT
    unit.write_bytes(b'legacy unit')
    self.assert_separate_registration()
    self.assertEqual(unit.read_bytes(), b'legacy unit')
    self.assertFalse((self.root / 'state').exists())

  def test_waits_for_active_guard_without_touching_it(self):
    self.active = b'active'
    def release(dt):
      if self.active == b'active':
        self.assertFalse(self.calls)
        self.assertEqual(dt, 1.)
        self.active = b'inactive'
      self.advance(dt)
    app.time.sleep.side_effect = release
    app._run(100_000_000_000)
    self.assertIn('Waiting for the existing Park service', sys.stdout.getvalue())
    self.assertEqual(self.events.count('up'), 1)

  def test_existing_service_finishing_login_while_waiting_avoids_duplicate(self):
    self.active = b'active'

    def complete(dt):
      self.assertFalse(self.events)
      self.active = b'inactive'
      (guard.park_state(create=True) / 'tailscaled.state').write_bytes(b'existing')
      guard.park_node(self.node, {'trial': True})
      self.advance(dt)

    app.time.sleep.side_effect = complete
    app._run(100_000_000_000)
    self.assertFalse(self.calls)
    reg.create_wake.assert_not_called()
    self.assertIn('already saved locally', sys.stdout.getvalue())

  def test_failed_unit_does_not_block_sign_in(self):
    self.active, self.loaded = b'failed', b'loaded'
    self.assert_separate_registration()

  def test_busy_service_deadline_does_not_start_a_second_daemon(self):
    self.active = b'activating'
    with self.assertRaises(TimeoutError):
      app._run(12_000_000_000)
    self.assertFalse(self.calls)
    reg.create_wake.assert_not_called()

  def test_loaded_service_gets_separate_registration(self):
    setup = self.make_inert_trial()
    self.loaded = b'loaded'
    self.assert_separate_registration()
    self.assert_files_unchanged(setup)
    self.assertFalse((self.root / 'state').exists())

  def test_unusable_node_receipt_is_not_reported_as_registered(self):
    node = self.root / 'conditional_park_node.json'
    node.write_bytes(b'{"id":"other","ip":"invalid"}')
    state = guard.park_state(create=True) / 'tailscaled.state'
    state.write_bytes(b'unknown')
    self.assert_separate_registration()
    self.assertEqual(node.read_bytes(), b'{"id":"other","ip":"invalid"}')
    self.assertEqual(state.read_bytes(), b'unknown')

  def test_missing_inode_receipt_preserves_older_installation(self):
    node = self.root / 'conditional_park_node.json'
    node.write_bytes(b'{"id":"other","ip":"100.64.0.1"}')
    state = self.root / 'state'
    state.mkdir()
    self.assert_separate_registration()
    self.assertEqual(list(state.iterdir()), [])

  def test_service_query_failure_leaves_everything_untouched(self):
    guard.run.side_effect = subprocess.CalledProcessError(1, 'systemctl')
    with self.assertRaises(subprocess.CalledProcessError):
      app._run(100_000_000_000)
    self.assertFalse(self.events)
    reg.create_wake.assert_not_called()

  def test_existing_runtime_left_alone(self):
    guard.RUNTIME.mkdir()
    marker = guard.RUNTIME / 'busy'
    marker.write_bytes(b'original')
    self.assert_separate_registration()
    self.assertEqual(marker.read_bytes(), b'original')
    self.assertTrue(guard.run.called)

  def test_installed_auto_access_is_not_given_a_new_identity(self):
    setup = self.make_inert_trial()
    config = self.root / 'conditional_modes.json'
    config.write_bytes(guard.encode({**json.loads(setup[config]), 'trial': False, 'boot_restore': True}))
    setup[config] = config.read_bytes()
    self.assert_separate_registration()
    self.assert_files_unchanged(setup)
    self.assertFalse((self.root / 'conditional_park_node.json').exists())

  def test_malformed_old_config_is_not_modified(self):
    config = self.root / 'conditional_modes.json'
    config.write_bytes(b'not a config')
    self.assert_separate_registration()
    self.assertEqual(config.read_bytes(), b'not a config')

  def test_separate_conflict_preserves_completed_candidate(self):
    self.loaded = b'loaded'
    separate = self.root / 'registration-only'
    original = app._sign_in

    def conflict(session, state):
      status = original(session, state)
      separate.mkdir()
      (separate / 'existing').write_bytes(b'existing')
      return status

    with patch.object(app, '_sign_in', side_effect=conflict), self.assertRaisesRegex(ValueError, 'registration_changed'):
      app._run(100_000_000_000)
    self.assertEqual((separate / 'existing').read_bytes(), b'existing')
    self.assertEqual((self.root / '.enroll-unconfirmed/state/tailscaled.state').read_bytes(), b'new')
    self.assertEqual(guard.ROOT, self.root)
    self.assertFalse((self.root / 'conditional_park_node.json').exists())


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
