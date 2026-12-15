"""Freeze the PV5 opt-in before worker imports. Read existing JetLink reports only."""
import json
import os
import time

from openpilot.common.jetlink_status import LINK_STATUS, MODEL_STATUS
from openpilot.common.jetson_model import is_jetson

PARAM = 'Pv5RustFast'
TTL = 5.


def configure(params):
  """Manager startup only. A changed setting cannot split forked and spawned workers."""
  from openpilot.common import pv5_fast
  for key in ('PV5_RUST_LIB', 'PV5_RUST_FAST', 'PV5_RUST_AIO'):
    os.environ.pop(key, None)
  pv5_fast._library.cache_clear()
  os.environ['PV5_RUST_MANAGED'] = 'off'
  try:
    if not params.get_bool(PARAM):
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
  result = dict(requested=requested, latched=mode in ('1', 'missing', 'invalid'), enabled=enabled,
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
