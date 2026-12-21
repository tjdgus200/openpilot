"""Local first sign-in for the Park node from qualified Park or detached Home.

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

from openpilot.common import pv5_park_ssh as menu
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
    # Never wait out an interactive login after losing the admitted mode.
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
    mode, _ = guard.eligible(samples, now, ['detached_home'])
    if not mode and samples.get('pandaStates', {}).get('board_count'):
      mode, _ = guard.eligible(samples, now, guard.PARK_MODES, registration=True)
    state = self.gate.tick(mode, now)
    if state == 'close':
      raise RuntimeError('park_condition_lost')
    return state in ('open', 'keep')

  def wait_for_mode(self):
    print('Waiting for detached Home or PV5 in Park, stopped with driving assistance off.', flush=True)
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


@contextlib.contextmanager
def _identity_root(folder):
  # The pinned guard's receipt validators use ROOT. Scope only local file
  # operations to this directory, never a running daemon or the Home service.
  previous = guard.ROOT
  try:
    guard.ROOT = folder
    yield
  finally:
    guard.ROOT = previous


def _already_saved(root):
  node = root / 'conditional_park_node.json'
  if not os.path.lexists(node):
    return False
  try:
    guard.protected(node, private=True)
    if not 0 < node.stat().st_size <= 256:
      return False
    saved = json.loads(node.read_bytes())
    if not isinstance(saved, dict) or not isinstance(saved.get('ip'), str):
      return False
    with _identity_root(root):
      primary = guard.park_state() / 'tailscaled.state'
      if not primary.stat().st_size:
        return False
      # Reuse the pinned guard's read-only ID, address and receipt checks.
      local = {'Self': {'ID': saved.get('id'), 'TailscaleIPs': [saved['ip']]}}
      guard.park_node(local, {'trial': False, 'park_node': saved})
      return True
  except (OSError, ValueError):
    return False


def _service_idle():
  state = guard.run(['systemctl', 'show', guard.PARK_UNIT, '-p', 'ActiveState', '--value'])
  return state.strip() in (b'inactive', b'failed')


def _wait_for_idle(deadline):
  # An active guard can reject a foreign daemon even on another socket.
  # Never restart it, and never launch a second login while it is active.
  if not _service_idle():
    print('Waiting for the existing Park service to finish.', flush=True)
    while True:
      time.sleep(min(1., registration.remaining(deadline)))
      registration.remaining(deadline)
      if _service_idle():
        return


def _can_use_park():
  """An inert trial can receive its first node. Never replace an installation."""
  if os.path.lexists(guard.RUNTIME) or os.path.lexists(guard.ROOT / 'conditional_park_node.json'):
    return False
  try:
    modes = guard.ROOT / 'conditional_modes.json'
    unit = guard.ROOT / guard.PARK_UNIT
    if os.path.lexists(unit):
      guard.protected(unit)
    if os.path.lexists(modes):
      guard.protected(modes, private=True)
      if modes.stat().st_size > 4096:
        return False
      config = json.loads(modes.read_bytes())
      if (not isinstance(config, dict) or config.get('trial') is not True or config.get('boot_restore')
          or 'park_node' in config or config.get('park_sidecar') is not True
          or guard.installed_policy(config) not in (guard.PARK_POLICY, guard.PARK_COMPAT_POLICY)):
        return False
    elif os.path.lexists(unit):
      return False
    if os.path.lexists(guard.ROOT / 'state') or os.path.lexists(guard.ROOT / 'conditional_state_dir.json'):
      if next(guard.park_state().iterdir(), None) is not None:
        return False
    # A loaded service could be started outside the installer lock. Only
    # publish into an empty, unlinked destination. Otherwise save separately.
    if os.path.lexists(guard.RUNTIME_UNITS / guard.PARK_UNIT):
      return False
    load = ['systemctl', 'show', guard.PARK_UNIT, '-p', 'LoadState', '--value']
    return _service_idle() and guard.run(load).strip() == b'not-found'
  except (OSError, ValueError, subprocess.SubprocessError):
    return False


def _check_binaries():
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


def _publish(candidate, state, status, use_park):
  primary = state / 'tailscaled.state'
  with _identity_root(candidate):
    if guard.park_state() != state or not primary.stat().st_size:
      raise ValueError('park_state_unconfirmed')
    guard.park_node(status, {'trial': True})

  # Do not let installation changes during browser sign-in redirect a login.
  # The separate profile is never read by systemd, the guard or Home.
  if not use_park or not _can_use_park():
    separate = guard.ROOT / 'registration-only'
    if os.path.lexists(separate):
      raise ValueError('park_registration_changed')
    candidate.rename(separate)
    return 'Park device registered separately. Existing service and SSH settings unchanged.'

  # Keep the inode of the empty trial state directory and its original receipt.
  # Exclusive hard links fail on conflict instead of replacing an identity.
  dest = guard.park_state(create=True)
  if next(dest.iterdir(), None) is not None:
    raise ValueError('park_state_changed')
  node = candidate / 'conditional_park_node.json'
  os.link(node, guard.ROOT / node.name)
  for item in state.iterdir():
    if item != primary:
      if os.path.lexists(dest / item.name):
        raise ValueError('park_state_changed')
      item.rename(dest / item.name)
  os.link(primary, dest / primary.name)
  primary.unlink()
  guard.park_state()
  return 'Park device registered. Access qualification remains separate.'


def _has_registration(*, announce=True):
  if any(guard.ROOT.glob('.enroll-*')):
    raise ValueError('park_registration_recovery_required')
  separate = guard.ROOT / 'registration-only'
  if os.path.lexists(separate):
    guard.protected(separate, directory=True, private=True)
    if not _already_saved(separate):
      raise ValueError('park_registration_recovery_required')
    if announce:
      print('Separate Park registration already saved locally. No new login started.', flush=True)
    return True
  if _already_saved(guard.ROOT):
    if announce:
      print('Park registration already saved locally. No new login started.', flush=True)
    return True
  return False


def _refresh_web_marker():
  # Called only under the registration lock. Never expose a node ID, address
  # or state directory to the web user, or manufacture a qualification marker.
  marker = menu.REGISTRATION_MARKER
  try:
    saved = _has_registration(announce=False)
  except (OSError, ValueError):
    marker.unlink(missing_ok=True)
    raise
  if saved:
    guard.atomic(marker, b'', 0o644)
  else:
    marker.unlink(missing_ok=True)


def refresh_after_boot():
  """Recognize registrations saved by older versions without logging in."""
  guard.check_platform()
  guard.select_park_sidecar()
  guard.protected(guard.ENROLLED_ROOT, directory=True)
  if not os.path.lexists(guard.ROOT):
    menu.REGISTRATION_MARKER.unlink(missing_ok=True)
    return
  with registration.registration_lock():
    guard.protected(guard.ROOT, directory=True, private=True)
    _refresh_web_marker()


def _run(deadline):
  if _has_registration():
    return
  _check_binaries()
  registration.inspect_wake()
  _wait_for_idle(deadline)
  if _has_registration():
    return
  use_park = _can_use_park()
  _, wake = registration.create_wake(expiry_ns=deadline)
  try:
    try:
      session = ParkSession(deadline)
    except ImportError:
      raise RuntimeError('park_vehicle_sources_unavailable') from None
    while True:
      session.wait_for_mode()
      if _service_idle():
        break
      # Drop the previous admission and require fresh samples after the wait.
      _wait_for_idle(deadline)
      session.gate = guard.Gate()
    if _has_registration():
      return
    with _staging(session) as staging, tempfile.TemporaryDirectory(dir=registration.WAKE.parent, prefix='pv5-enroll-') as runtime:
      with _identity_root(staging):
        state = guard.park_state(create=True)
      # Use an isolated root-only socket, never a Home or service socket.
      previous = guard.SOCKET
      try:
        guard.SOCKET = str(Path(runtime) / 'tailscaled.sock')
        status = _sign_in(session, state)
      finally:
        guard.SOCKET = previous
      # _sign_in checked the live gate through the final status response.
      # The daemon is now stopped. Its shutdown may outlast a gate tick.
      registration.remaining(deadline)
      result = _publish(staging, state, status, use_park)
  finally:
    registration.remove_owned_wake(registration.WAKE, wake)
  print(result, flush=True)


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
      _refresh_web_marker()
  return 0


if __name__ == '__main__':
  if sys.argv[1:] != ['--refresh-web-marker']:
    raise SystemExit(2)
  try:
    refresh_after_boot()
  except (OSError, ValueError, RuntimeError):
    raise SystemExit(1) from None
