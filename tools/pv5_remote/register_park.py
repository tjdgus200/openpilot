"""Local, one-shot Park sidecar registration with a hard boot-time deadline.

Run from the local PV5 terminal as root. The wake file is a short-lived,
fail-closed local registration wake for the hardware power path. This module
never changes the installed guard or its pinned digest.
"""
import argparse
import contextlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import time

WAKE = Path('/run/pv5-park-registration-wake')
LOCK = Path('/run/pv5-park-registration.lock')
RUNTIME = Path('/run/pv5-park-remote')
TAILSCALE = Path('/data/pv5-remote-access/1.104.5/tailscale')
OPENPILOT = Path('/data/openpilot')
MAX_NS = 900_000_000_000


def boot_ns():
  return time.clock_gettime_ns(time.CLOCK_BOOTTIME)


def is_root():
  return hasattr(os, 'geteuid') and os.geteuid() == 0


def create_wake(path=WAKE, *, now_ns=None, expiry_ns=None, owner_uid=0):
  """Create an exclusive root-owned 0644 ASCII expiry file; never renew it."""
  if not is_root():
    raise PermissionError('root_required')
  now_ns = boot_ns() if now_ns is None else now_ns
  expiry = now_ns + MAX_NS if expiry_ns is None else expiry_ns
  if not now_ns < expiry <= now_ns + MAX_NS:
    raise ValueError('invalid_wake_expiry')
  flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0)
  fd = os.open(path, flags, 0o644)
  identity = None
  try:
    st = os.fstat(fd)
    identity = (st.st_dev, st.st_ino)
    if not stat.S_ISREG(st.st_mode) or st.st_uid != owner_uid or st.st_nlink != 1:
      raise OSError('unsafe_wake_file')
    os.fchmod(fd, 0o644)
    data = (str(expiry) + '\n').encode('ascii')
    if os.write(fd, data) != len(data):
      raise OSError('short_wake_write')
    os.fsync(fd)
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or st.st_uid != owner_uid or stat.S_IMODE(st.st_mode) != 0o644:
      raise OSError('unsafe_wake_file')
    return expiry, (st.st_dev, st.st_ino)
  except BaseException:
    if identity is not None:
      remove_owned_wake(path, identity)
    raise
  finally:
    try:
      os.close(fd)
    except OSError:
      pass


def remove_owned_wake(path, identity):
  try:
    st = path.lstat()
    if stat.S_ISREG(st.st_mode) and (st.st_dev, st.st_ino) == identity:
      path.unlink()
  except FileNotFoundError:
    pass


def remaining(deadline):
  left = deadline - boot_ns()
  if left <= 0:
    raise TimeoutError('registration_deadline_expired')
  return left / 1_000_000_000


def reject_remote_invocation():
  if any(os.environ.get(name) for name in ('SSH_CONNECTION', 'SSH_CLIENT', 'SSH_TTY')):
    raise PermissionError('local_terminal_required')


@contextlib.contextmanager
def registration_lock(path=LOCK, *, owner_uid=0):
  import fcntl
  if not is_root():
    raise PermissionError('root_required')
  flags = os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0)
  fd = os.open(path, flags, 0o600)
  try:
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or st.st_uid != owner_uid or st.st_nlink != 1:
      raise OSError('unsafe_registration_lock')
    os.fchmod(fd, 0o600)
    try:
      fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
      if exc.errno in (11, 35):
        raise RuntimeError('registration_already_running') from None
      raise
    yield
  finally:
    os.close(fd)


def inspect_wake(path=WAKE, *, now_ns=None, owner_uid=0):
  """Reject a live/malformed marker; safely unlink an expired root file."""
  now_ns = boot_ns() if now_ns is None else now_ns
  try:
    before = path.lstat()
  except FileNotFoundError:
    return False
  if (not stat.S_ISREG(before.st_mode) or before.st_uid != owner_uid
      or before.st_nlink != 1 or stat.S_IMODE(before.st_mode) != 0o644):
    raise RuntimeError('unsafe_existing_wake')
  fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
  try:
    opened = os.fstat(fd)
    if (not stat.S_ISREG(opened.st_mode) or opened.st_uid != owner_uid or opened.st_nlink != 1
        or (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino)):
      raise RuntimeError('wake_changed_during_check')
    raw = os.read(fd, 128)
    if os.read(fd, 1):
      raise RuntimeError('malformed_existing_wake')
  finally:
    os.close(fd)
  try:
    text = raw.decode('ascii')
    if not text.endswith('\n') or not text[:-1].isascii() or not text[:-1].isdecimal():
      raise ValueError
    expiry = int(text[:-1])
  except (UnicodeDecodeError, ValueError):
    raise RuntimeError('malformed_existing_wake') from None
  after = path.lstat()
  if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino) or not stat.S_ISREG(after.st_mode):
    raise RuntimeError('wake_changed_during_check')
  if expiry > now_ns:
    raise RuntimeError('registration_already_active')
  path.unlink()
  return True


def run_checked(argv, deadline, **kwargs):
  result = subprocess.run(argv, stdin=None, timeout=remaining(deadline), check=False, **kwargs)
  if result.returncode:
    raise RuntimeError('step_failed_' + str(result.returncode))


def await_socket(deadline, *, owner_uid=0):
  socket = RUNTIME / 'tailscaled.sock'
  while remaining(deadline):
    service = subprocess.run(['systemctl', 'show', 'pv5-park-remote.service', '-p', 'ActiveState', '--value'],
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             timeout=min(5, remaining(deadline)), check=False)
    service_state = service.stdout.strip() if service.returncode == 0 else b''
    if service_state in (b'failed', b'dead'):
      raise RuntimeError('park_trial_failed')
    if service_state == b'inactive':
      raise RuntimeError('park_trial_not_active')
    try:
      parent = RUNTIME.lstat()
      st = socket.lstat()
      if (not stat.S_ISDIR(parent.st_mode) or parent.st_uid != owner_uid
          or stat.S_IMODE(parent.st_mode) & 0o022):
        raise RuntimeError('unsafe_park_runtime')
      if stat.S_ISSOCK(st.st_mode) and st.st_uid == owner_uid:
        status = subprocess.run([str(TAILSCALE), '--socket=' + str(socket), 'status', '--json', '--peers=false'],
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, timeout=min(5, remaining(deadline)), check=False)
        try:
          state = json.loads(status.stdout).get('BackendState')
        except (UnicodeDecodeError, json.JSONDecodeError, AttributeError):
          state = None
        if state is None and status.returncode and any(
            marker in status.stderr.lower() for marker in (b'unknown flag', b'flag provided but not defined')
        ):
          status = subprocess.run([str(TAILSCALE), '--socket=' + str(socket), 'status', '--json'],
                                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, timeout=min(5, remaining(deadline)), check=False)
          try:
            state = json.loads(status.stdout).get('BackendState')
          except (UnicodeDecodeError, json.JSONDecodeError, AttributeError):
            state = None
        if state == 'NeedsLogin' or (status.returncode == 0 and state in ('Running', 'Stopped')):
          return
    except FileNotFoundError:
      pass
    except subprocess.TimeoutExpired:
      pass
    time.sleep(min(0.5, remaining(deadline)))
  raise TimeoutError('park_socket_not_ready')


def guard_digest(path):
  import hashlib
  return hashlib.sha256(path.read_bytes().replace(b'\r\n', b'\n')).hexdigest()


def guard_command(action, expected_digest):
  script = Path(__file__).with_name('conditional_remote.py')
  if guard_digest(script) != expected_digest:
    raise RuntimeError('guard_identity_changed')
  env = {'PATH': '/usr/sbin:/usr/bin:/sbin:/bin',
         'PYTHONPATH': '/data/openpilot/pydeps:/data/openpilot',
         'PYTHONDONTWRITEBYTECODE': '1'}
  return [sys.executable, str(script), action], env


def finish_enable(deadline, expected_digest, *, runner=subprocess.run, sleep=time.sleep):
  retry_deadline = min(deadline, boot_ns() + 120_000_000_000)
  command, env = guard_command('--enable-park-sidecar', expected_digest)
  while boot_ns() < retry_deadline:
    remaining(deadline)
    try:
      result = runner(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                      stderr=subprocess.PIPE, timeout=remaining(deadline), check=False,
                      env=env, cwd=OPENPILOT)
    except subprocess.TimeoutExpired:
      raise TimeoutError('local_finish_timeout') from None
    detail = None
    try:
      detail = json.loads(result.stdout)
      stage, reason = detail.get('stage'), detail.get('reason')
    except (UnicodeDecodeError, json.JSONDecodeError, AttributeError, TypeError):
      stage, reason = None, None
    if result.returncode == 0:
      if (isinstance(detail, dict) and detail.get('park_auto_qualified') is True
          and detail.get('local_trial_pid_audit_passed') is True and detail.get('boot_enabled') is True):
        print('Park registration completed.')
        return
      raise RuntimeError('local_finish_home_enable_success_mismatch')
    if (not isinstance(detail, dict) or detail.get('success') is not False
        or stage != 'home_enable' or reason != 'pc_bootstrap_refused'):
      safe_stage = stage if isinstance(stage, str) and stage.isascii() and stage.replace('_', '').isalnum() else 'unknown'
      safe_reason = reason if isinstance(reason, str) and reason.isascii() and reason.replace('_', '').isalnum() else 'guard_failed'
      raise RuntimeError('local_finish_' + safe_stage + '_' + safe_reason)
    sleep(min(1, remaining(retry_deadline)))
  raise TimeoutError('registration_deadline_expired_waiting_for_pc_receipt')


def trial_stop_state(deadline):
  while remaining(deadline):
    result = subprocess.run(['systemctl', 'show', 'pv5-park-remote.service', '-p', 'ActiveState',
                             '-p', 'Result', '-p', 'ExecMainStatus'],
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            timeout=min(5, remaining(deadline)), check=False)
    if result.returncode == 0:
      values = dict(line.partition('=')[::2] for line in result.stdout.decode('ascii', 'strict').splitlines() if '=' in line)
      if values.get('ActiveState') in ('inactive', 'failed', 'dead'):
        if values.get('ActiveState') != 'inactive' or values.get('Result') != 'success' or values.get('ExecMainStatus') != '0':
          raise RuntimeError('park_trial_failed')
        return
    time.sleep(min(0.5, remaining(deadline)))
  raise TimeoutError('registration_deadline_expired_waiting_for_pc_verification')


def run_sequence(deadline, *, runner=run_checked, socket_wait=await_socket,
                 stopped_wait=trial_stop_state, finish=finish_enable,
                 wake_create=create_wake, wake_remove=remove_owned_wake):
  script = Path(__file__).with_name('conditional_remote.py')
  expected_digest = guard_digest(script)
  install, env = guard_command('--install-park-sidecar', expected_digest)
  runner(install, deadline, env=env, cwd=OPENPILOT)
  _, identity = wake_create(expiry_ns=deadline)
  try:
    socket_wait(deadline)
    runner([str(TAILSCALE), '--socket=' + str(RUNTIME / 'tailscaled.sock'), 'up',
            '--hostname=pv5-park-remote', '--accept-dns=false',
            '--accept-routes=false', '--ssh=false'], deadline)
    runner([str(TAILSCALE), '--socket=' + str(RUNTIME / 'tailscaled.sock'), 'ip', '-4'], deadline)
    print('Complete PC --verify-park-sidecar. Waiting for its trial to stop.', flush=True)
    stopped_wait(deadline)
    finish(deadline, expected_digest)
  finally:
    wake_remove(WAKE, identity)


def enroll():
  reject_remote_invocation()
  deadline = boot_ns() + MAX_NS
  with registration_lock():
    inspect_wake()
    run_sequence(deadline)
  return 0


def main():
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument('--register-only', action='store_true',
                      help='Sign in a new Park device only. No SSH, service installation or automatic access.')
  args = parser.parse_args()
  try:
    if args.register_only:
      reject_remote_invocation()
      from tools.pv5_remote.park_enrollment import register_only
      return register_only()
    return enroll()
  except (OSError, RuntimeError, TimeoutError, ValueError, subprocess.TimeoutExpired, EOFError, KeyboardInterrupt) as exc:
    reason = str(exc)
    if not reason.isascii() or not reason.replace('_', '').isalnum():
      reason = type(exc).__name__
    print('Park registration stopped: ' + reason, file=sys.stderr)
    return 1


if __name__ == '__main__':
  raise SystemExit(main())
