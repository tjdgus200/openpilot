"""Freeze the PV5 opt-in before worker imports. Read existing JetLink reports only."""
import json
import os
from pathlib import Path
import stat
import tempfile
import time

from openpilot.common.jetlink_status import LINK_STATUS, MODEL_STATUS
from openpilot.common.jetson_model import is_jetson

PARAM = 'Pv5RustFast'
TTL = 5.
BOOT_CHOICE = Path('/dev/shm/carrot-pv5-rust-boot')


def _read_choice():
  def open_choice(path, flags):
    return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)
  with open(BOOT_CHOICE, 'rb', opener=open_choice) as stream:
    info = os.fstat(stream.fileno())
    if not stat.S_ISREG(info.st_mode) or info.st_uid not in (0, os.geteuid()) or info.st_mode & 0o022:
      raise ValueError('Invalid Rust boot choice')
    value = stream.read(2)
  if value not in (b'0', b'1'):
    raise ValueError('Invalid Rust boot choice')
  return value == b'1'


def boot_choice(params):
  """First reader wins for this boot, even if the web watchdog starts before manager."""
  try:
    return _read_choice()
  except FileNotFoundError:
    pass
  # /dev/shm survives manager restarts and is cleared by a device reboot.
  # Publish a complete byte without overwriting another process's choice.
  with tempfile.NamedTemporaryFile(dir=BOOT_CHOICE.parent) as tmp:
    tmp.write(b'1' if params.get_bool(PARAM) else b'0')
    tmp.flush()
    os.fchmod(tmp.fileno(), 0o644)
    try:
      os.link(tmp.name, BOOT_CHOICE)
    except FileExistsError:
      pass
  return _read_choice()


def configure(params):
  """Manager startup only. A changed setting cannot split forked and spawned workers."""
  from openpilot.common import pv5_fast
  for key in ('PV5_RUST_LIB', 'PV5_RUST_FAST', 'PV5_RUST_AIO'):
    os.environ.pop(key, None)
  pv5_fast._library.cache_clear()
  os.environ['PV5_RUST_MANAGED'] = 'off'
  try:
    if not boot_choice(params):
      return
    os.environ['PV5_RUST_MANAGED'] = 'invalid'
    from openpilot.selfdrive.navigation.local_tiles import is_pv5
    if not is_pv5(params.get('CarParamsPersistent')):
      return
    os.environ['PV5_RUST_MANAGED'] = 'missing'
    if pv5_fast.packaged() is None:
      return
    os.environ.update(PV5_RUST_MANAGED='1', PV5_RUST_FAST='1', PV5_RUST_AIO='1')
  except Exception:
    # An unrecognized parameter or unreadable identity must not block boot.
    os.environ['PV5_RUST_MANAGED'] = 'invalid'


def _report(path):
  try:
    with path.open('rb') as stream:
      raw = stream.read(65537)
    if len(raw) <= 65536:
      data = json.loads(raw)
      if isinstance(data, dict):
        return data
  except (OSError, ValueError, RecursionError):
    pass
  return {}


def _sample(record, now, remote=False):
  if not record:
    return 'unknown', 0
  if remote and (not is_jetson(record.get('peer')) or record.get('state') not in ('ready', 'parked')):
    return 'unknown', 0
  stamp = record.get('telemetry_updated' if remote else 'updated')
  if type(stamp) not in (int, float) or not now - TTL <= stamp <= now:
    return 'stale', 0
  if remote:
    telemetry = record.get('telemetry')
    data = telemetry.get('pv5_rust') if isinstance(telemetry, dict) else None
  else:
    data = record.get('rust')
  if not isinstance(data, dict):
    return 'unknown', 0
  state, calls, age = data.get('state'), data.get('calls'), data.get('age')
  if type(calls) is not int or not 0 <= calls < 2**53 or state not in ('off', 'missing', 'active', 'ready', 'stale'):
    return 'invalid', 0
  if state == 'active':
    if not calls or type(age) not in (int, float) or not 0 <= age <= TTL or age + (now - stamp) > TTL:
      return 'stale', 0
  elif state != 'stale' and calls:
    return 'invalid', 0
  return state, calls


def snapshot():
  from openpilot.common.params import Params
  requested = Params().get_bool(PARAM)
  # The web watchdog normally starts before manager and cannot inherit its
  # environment. Use the supervised USB owner's fresh report instead.
  link, model = _report(LINK_STATUS), _report(MODEL_STATUS)
  now = time.monotonic()
  stamp = link.get('updated')
  mode = link.get('rust_boot') if type(stamp) in (float, int) and now - TTL <= stamp <= now else None
  if mode not in ('1', 'off', 'missing', 'invalid'):
    mode = os.getenv('PV5_RUST_MANAGED', 'unknown')
  enabled = mode == '1'
  latched = mode in ('1', 'missing', 'invalid')
  if mode == 'unknown':
    try:
      latched = _read_choice()
    except (OSError, ValueError):
      latched = None
  result = dict(requested=requested, latched=latched, enabled=enabled, mode_known=mode != 'unknown',
                comma='unknown', jetson='unknown', comma_calls=0, jetson_calls=0)
  if not enabled:
    result['comma'] = mode if mode in ('off', 'invalid', 'missing') else 'unknown'
    if mode == 'off':
      result['jetson'] = 'off'
    return result
  local = [_sample(entry, now) for entry in (link, model)]
  result['comma'] = next(s for s in ('active', 'missing', 'invalid', 'ready', 'stale', 'off', 'unknown')
                         if any(state == s for state, _ in local))
  result['comma_calls'] = sum(n for state, n in local if state == 'active')
  result['jetson'], result['jetson_calls'] = _sample(link, now, remote=True)
  return result
