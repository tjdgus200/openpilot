"""Local first sign-in for Park. No SSH listener, forwarding, qualification or unit.

Only a fresh, private daemon ever runs here. Never start it on saved state:
the normal Park service may have persisted a Serve mapping on that node.
"""
import contextlib
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time

from tools.pv5_remote import conditional_remote as guard
from tools.pv5_remote import register_park as registration
from tools.pv5_remote.restore_supervisor import qualified_interpreter

# Set the death signal in a fresh interpreter, not a preexec_fn in a process
# with messaging threads. Check for death in the fork-to-prctl window too.
_EXEC = """
import ctypes, os, signal, sys
if ctypes.CDLL(None).prctl(1, signal.SIGKILL, 0, 0, 0) or os.getppid() != int(sys.argv[1]):
  sys.exit(1)
os.nice(19)
os.sched_setaffinity(0, {0, 1, 2, 3})
os.execv(sys.argv[2], sys.argv[2:])
"""


@contextlib.contextmanager
def _child(argv, *, interactive=False, capture=False):
  child = subprocess.Popen(
    [sys.executable, '-I', '-S', '-B', '-c', _EXEC, str(os.getpid()), *argv],
    env={'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'GOMAXPROCS': '1'},
    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE if capture else (None if interactive else subprocess.DEVNULL),
    stderr=None if interactive else subprocess.DEVNULL,
  )
  try:
    yield child
  except BaseException:
    # Never wait out an interactive login when Park eligibility is lost.
    if child.poll() is None:
      child.kill()
    raise
  finally:
    if child.poll() is None:
      child.terminate()
    try:
      child.wait(timeout=1)
    except subprocess.TimeoutExpired:
      child.kill()
      child.wait()
    if child.stdout is not None:
      child.stdout.close()


class ParkSession:
  def __init__(self, deadline):
    self.deadline = deadline
    self.source = guard.Source()
    self.gate = guard.Gate()
    self.signed_in = False

  def check(self):
    registration.remaining(self.deadline)
    samples = self.source.read()
    now = time.monotonic()
    mode, _ = guard.eligible(samples, now, guard.PARK_MODES, registration=True)
    if not samples.get('pandaStates', {}).get('board_count'):
      mode = ''
    state = self.gate.tick(mode, now)
    if state == 'close':
      raise RuntimeError('park_condition_lost')
    return state in ('open', 'keep')

  def wait_for_park(self):
    print('Waiting for PV5 in Park, stopped with driving assistance off.', flush=True)
    while not self.check():
      time.sleep(0.05)


def _check_daemon(daemon, session):
  if not session.check() or daemon.poll() is not None:
    raise RuntimeError('park_daemon_not_running')


def _sign_in(session, folder):
  socket = '--socket=' + guard.SOCKET
  cli = [str(guard.BIN / 'tailscale'), socket]
  if not session.check():
    raise RuntimeError('park_condition_lost')
  with _child([str(guard.BIN / 'tailscaled'), '--tun=userspace-networking',
               '--statedir=' + str(folder), socket, '--port=0']) as daemon:
    started = time.monotonic()
    while True:
      _check_daemon(daemon, session)
      if time.monotonic() - started > 15:
        raise TimeoutError('park_socket_not_ready')
      try:
        guard.owned_daemon_socket(daemon.pid)
        break
      except (FileNotFoundError, ConnectionRefusedError):
        time.sleep(0.05)
    _check_daemon(daemon, session)
    with _child([*cli, 'up', '--hostname=pv5-park-remote', '--accept-dns=false',
                 '--accept-routes=false', '--ssh=false'], interactive=True) as login:
      while login.poll() is None:
        _check_daemon(daemon, session)
        time.sleep(0.05)
      if login.returncode:
        raise RuntimeError('park_sign_in_failed')
      session.signed_in = True
    _check_daemon(daemon, session)
    guard.owned_daemon_socket(daemon.pid)
    with _child([*cli, 'status', '--json', '--peers=false'], capture=True) as status:
      timeout = time.monotonic() + 10
      while True:
        _check_daemon(daemon, session)
        if time.monotonic() >= timeout:
          raise TimeoutError('park_status_timeout')
        try:
          data, _ = status.communicate(timeout=0.05)
          break
        except subprocess.TimeoutExpired:
          continue
      if status.returncode or len(data) > 262144:
        raise RuntimeError('park_status_failed')
      result = json.loads(data)
      if (not isinstance(result, dict) or result.get('BackendState') != 'Running'
          or not isinstance(result.get('Self'), dict) or not isinstance(result['Self'].get('TailscaleIPs'), list)):
        raise RuntimeError('park_identity_unconfirmed')
      _check_daemon(daemon, session)
      return result


def _fresh_state():
  if any(guard.ROOT.glob('.enroll-*')):
    raise ValueError('park_registration_recovery_required')
  if (any(os.path.lexists(guard.ROOT / name) for name in
          ('conditional_modes.json', 'conditional_park_node.json', guard.PARK_UNIT))
      or os.path.lexists(guard.RUNTIME)
      or guard.run(['systemctl', 'show', guard.PARK_UNIT, '-p', 'ActiveState', '--value']).strip() != b'inactive'):
    raise ValueError('park_setup_already_present')
  guard.protected(guard.BIN, directory=True)
  for name, digest in guard.BINARY_SHA.items():
    binary = guard.BIN / name
    guard.protected(binary)
    with binary.open('rb') as stream:
      actual = hashlib.sha256()
      while block := stream.read(1048576):
        actual.update(block)
    if actual.hexdigest() != digest:
      raise ValueError('enrolled_binary_identity')
  state = guard.park_state(create=True)
  if next(state.iterdir(), None) is not None:
    raise ValueError('park_state_already_present')
  return state


@contextlib.contextmanager
def _staging(session):
  # An interrupted login may already have created a node. Never blindly
  # register a second one or destroy its identity on a failed readback.
  with tempfile.TemporaryDirectory(dir=guard.ROOT, prefix='.enroll-') as directory:
    path = Path(directory)
    try:
      yield path
    except BaseException:
      if session.signed_in:
        path.rename(guard.ROOT / '.enroll-unconfirmed')
      raise


def _run(deadline):
  state = _fresh_state()
  registration.inspect_wake()
  _, wake = registration.create_wake(expiry_ns=deadline)
  try:
    try:
      session = ParkSession(deadline)
    except ImportError:
      raise RuntimeError('park_vehicle_sources_unavailable') from None
    session.wait_for_park()
    with _staging(session) as staging, tempfile.TemporaryDirectory(dir=registration.WAKE.parent, prefix='pv5-enroll-') as runtime:
      # Use an isolated root-only socket, never a Home or service socket.
      previous = guard.SOCKET
      try:
        guard.SOCKET = str(Path(runtime) / 'tailscaled.sock')
        status = _sign_in(session, staging)
      finally:
        guard.SOCKET = previous
      # The daemon has exited. Keep the inode bound by park_state's receipt.
      primary = staging / 'tailscaled.state'
      guard.protected(primary, private=True)
      if not primary.stat().st_size or primary.stat().st_nlink != 1:
        raise ValueError('park_state_unconfirmed')
      if guard.park_state() != state or next(state.iterdir(), None) is not None:
        raise ValueError('park_state_changed')
      registration.remaining(deadline)
      # Bind the node using the existing first-enrollment validator. This
      # saves just the node ID/address, never a trial or activation record.
      guard.park_node(status, {'trial': True})
      for item in staging.iterdir():
        if item != primary:
          item.rename(state / item.name)
      primary.rename(state / primary.name)
      guard.park_state()
  finally:
    registration.remove_owned_wake(registration.WAKE, wake)
  print('Park device registered. SSH is off. Access qualification remains separate.', flush=True)


def _cancel(_signum, _frame):
  raise KeyboardInterrupt


def register_only():
  registration.reject_remote_invocation()
  guard.check_platform()
  if any(os.environ.get(k) for k in ('SIMULATION', 'REPLAY', 'OPENPILOT_PREFIX', 'ZMQ')):
    raise ValueError('real_local_sources_required')
  interpreter = qualified_interpreter()
  if not os.environ.get('PV5_REGISTER_EXEC'):
    # sudo's default interpreter can lack capnp. Start the enrolled runtime
    # with the same module search path used by the vehicle service.
    os.chdir(registration.OPENPILOT)
    os.execve(interpreter, [interpreter, '-B', '-m', 'tools.pv5_remote.register_park', '--register-only'],
              {'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'PYTHONPATH': '/data/openpilot/pydeps:/data/openpilot',
               'PV5_REGISTER_EXEC': '1'})
    raise RuntimeError('qualified_interpreter_reexec_failed')
  if sys.executable != interpreter:
    raise RuntimeError('qualified_interpreter_mismatch')
  guard.select_park_sidecar()
  guard.sidecar_directory()
  deadline = registration.boot_ns() + registration.MAX_NS
  with contextlib.ExitStack() as stack:
    for sig in (signal.SIGHUP, signal.SIGTERM):
      stack.callback(signal.signal, sig, signal.signal(sig, _cancel))
    with registration.registration_lock(), registration.registration_lock(guard.ROOT / 'conditional_install.lock'):
      _run(deadline)
  return 0
