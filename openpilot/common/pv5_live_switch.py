"""Boot-local PV5 model handoff. Mobile and eGPU retain the launch selection.

The picker owns the request, modeld owns publication evidence, and Jetlink
owns engine progress. Tokens prevent an old write from completing a later pick.
"""
from functools import lru_cache
from pathlib import Path
import re
import secrets
import time

from openpilot.common import big_model_catalog as catalog

ROOT = Path('/dev/shm')
STATUS = 'carrot-jetlink.json'
REQUEST = 'pv5-jetson-pick.json'
PROOF = 'pv5-jetson-published.json'
ENGINE = 'pv5-jetson-engine.json'
HOST = 'pv5-jetson-host.json'
# Bind all nine models to the reviewed PV5 AR wide/quality index, including its size and digest.
FAMILY = 'pv5-host-2064-b486e1d6b61b06e6c88b5a972bd3c6ab7d8177ee4adc4fff39548b5d17f17c16.json'
MODELS = ('n16', 'flip-flop', 'ctv3m', 'light-speed', 'light-speed-2', 'fairy-tale-v1-1', 'n16-kr-v8', 'springbok', 'impala')


@lru_cache(maxsize=1)
def pins():
  result = {}
  for key in MODELS:
    value = catalog.usb_release(key)
    if (value and value['bundle']['url'].rsplit('/', 1)[-1] == FAMILY
        and value['profile'].startswith('jetson-pv5-')):
      result[key] = (value['source_commit'], value['model']['sha256'])
  return result


def read(name):
  return catalog.read_json(ROOT / name)


def fresh(record, ttl):
  stamp = record.get('updated')
  return type(stamp) in (float, int) and 0 <= time.monotonic() - stamp < ttl


def host_id():
  """Only the USB owner may bind a different, verified common-host profile."""
  base = catalog.effective_id()
  record = read(HOST)
  key = record.get('profile')
  if (isinstance(key, str) and key in pins() and base in pins()
      and record.get('boot') == catalog.boot_id() and record.get('base') == base
      and record.get('source_commit') == pins()[key][0]):
    return key
  return base


def local_override():
  return catalog.USB_PIN.with_name('local_host_release.json').exists()


def retry_requested(item):
  saved = catalog.read_json(catalog.storage() / 'selection.json')
  return saved.get('selected') == item['target'] and saved.get('retry_token') == item['token']


def desired():
  """An absent or corrupt preference is not an instruction to switch to N16."""
  if not Path('/TICI').is_file() or local_override():
    return None
  key = catalog.read_json(catalog.storage() / 'selection.json').get('selected')
  if (isinstance(key, str) and key in pins() and catalog.effective_id() in pins()
      and catalog.last_vehicle_is_pv5() and key in catalog.available()):
    return key
  return None


def eligible(status=None):
  """Only a ready, identified physical PV5 USB session can start a switch."""
  status = read(STATUS) if status is None else status
  peer = status.get('peer')
  if (status.get('state') != 'ready' or not fresh(status, 3.) or status.get('transport') != 'usb'
      or not isinstance(peer, dict) or peer.get('carrot_host') != 'jetson'
      or peer.get('carrot_internal_update_v1') is not True or not isinstance(status.get('sha256'), str)
      or peer.get('loaded') != status.get('sha256')
      or not catalog.last_vehicle_is_pv5() or local_override()):
    return None
  host = pins().get(host_id())
  if host and host[0] == peer.get('carrot_source_commit') and any(pin[1] == status['sha256'] for pin in pins().values()):
    return host[0]
  return None


def selection(key, *, defer_busy=False, status=None):
  """Called inside the existing picker lock. A normal reboot still uses preferences."""
  if not Path('/TICI').is_file():
    return None
  source = eligible(status)
  previous = request()
  if (previous and previous['state'] in ('requested', 'loading', 'ready')
      and previous['source_commit'] == pins().get(host_id(), (None,))[0]):
    if previous['target'] == key:
      return None
    if defer_busy and key in pins() and (previous['state'] == 'loading' or source is None):
      return None  # Save the preference without replacing an in-flight token.
    if previous['state'] == 'loading':
      raise ValueError('Jetson is still preparing the previous model')
    if key not in MODELS or source is None or key not in pins():
      raise ValueError('Wait for the current Jetson switch before saving a boot-only selection')
  if key not in MODELS:
    return None
  if source is None or key not in pins():
    return None
  if key == catalog.effective_id() == host_id() and previous is None:
    return None
  return dict(token=secrets.token_hex(16), target=key, source_commit=source,
              sha256=pins()[key][1], updated=time.monotonic())


@catalog.synchronized
def reconcile(status=None, *, cached=None):
  """Run outside modeld. Retrying a rejected graph requires a new user pick."""
  target = desired()
  if target is None:
    return
  item = request()
  status = read(STATUS) if status is None else status
  if item and item['source_commit'] == pins().get(host_id(), (None,))[0]:
    if item['state'] == 'loading':
      return
    if item['target'] == target:
      if item['state'] != 'failed':
        return
      if item['reason'] == 'not_cached':
        # Only the USB owner's verified SSD completion for this exact target
        # can rearm a miss. Use the normal deferred Park/standstill gates.
        peer = status.get('peer')
        if cached != target or not isinstance(peer, dict) or peer.get('pv5_ssd_v1') is not True:
          return
      elif item['reason'] == 'disconnected':
        # A stale ready snapshot from before the disconnect cannot rearm it.
        failed = evidence(item, ENGINE).get('updated')
        ready = status.get('updated')
        if type(failed) not in (float, int) or type(ready) not in (float, int) or not ready > failed:
          return
      elif not retry_requested(item):
        return
  pending = selection(target, defer_busy=True, status=status)
  if pending is not None:
    catalog.atomic_json(ROOT / REQUEST, dict(pending, deferred=True))


def evidence(req, name=PROOF):
  record = read(name)
  return record if record.get('token') == req['token'] else {}


def request():
  item = read(REQUEST)
  if not item:
    return None
  try:
    if (not isinstance(item.get('token'), str) or not re.fullmatch('[0-9a-f]{32}', item['token'])
        or not isinstance(item.get('target'), str) or item['target'] not in MODELS
        or item['sha256'] != pins()[item['target']][1]
        or not any(item['source_commit'] == source for source, _ in pins().values())):
      return None
    progress, proof = evidence(item, ENGINE), evidence(item)
    stage = progress.get('state', 'requested')
    if stage not in ('requested', 'loading', 'ready', 'failed'):
      stage = 'failed'
    reason = progress.get('reason', '')
    if proof.get('state') == 'failed':
      stage, reason = 'failed', 'internal_failed' if stage == 'requested' else 'validation'
    elif stage == 'ready' and proof.get('state') == 'active':
      stage = 'active'
    return dict(item, state=stage, reason=reason)
  except (KeyError, OSError, ValueError, TypeError):
    return None


def record(name, req, state, reason=''):
  try:
    if read(REQUEST).get('token') != req['token']:
      return False
    catalog.atomic_json(ROOT / name, dict(token=req['token'], state=state, reason=reason, updated=time.monotonic()))
    return True
  except (OSError, ValueError):
    return False


def ack(req, state):
  return state in ('waiting_control', 'internal', 'active', 'failed') and record(PROOF, req, state)


def owns_internal(req):
  proof = evidence(req)
  return (proof.get('state') == 'internal' and fresh(proof, .25)
          and read(REQUEST).get('token') == req['token'])


def matches(req, spec):
  from jetlink.spec import ModelSpec
  try:
    return (req['target'] in MODELS and req['sha256'] == spec.sha256
            and spec.to_dict() == ModelSpec.from_dict(catalog.model_spec(req['target'])).to_dict())
  except (AttributeError, KeyError, TypeError, OSError, ValueError):
    return False


def describe(result):
  if not Path('/TICI').is_file():
    return
  status = read(STATUS)
  source = eligible(status)
  item = request()
  if source:
    result['live_switch_models'] = list(pins())
  target = result['selected']
  runtime = read('carrot-jetlink-model.json')
  running = {}
  if fresh(runtime, 3.):
    if runtime.get('active') is True and source and runtime.get('sha256') == status.get('sha256'):
      current = next((key for key, (_, sha) in pins().items() if sha == runtime['sha256']), None)
      if current:
        running.update(backend='jetson', active=current)
    elif runtime.get('active') is False:
      running.update(backend='internal')
      key = runtime.get('internal_model')
      if isinstance(key, str) and key in result.get('internal_models', catalog.INTERNAL):
        running.update(active=key)
    if 'active' in running:
      result['running_model'] = running
  peer = status.get('peer')
  if fresh(status, 3.) and (status.get('transport') not in (None, 'usb', 'auto')
                            or isinstance(peer, dict) and peer.get('carrot_host') not in (None, 'jetson')):
    return
  update = status.get('host_update')
  if (fresh(status, 3.) and status.get('state') == 'updating' and isinstance(update, dict)
      and update.get('state') in ('waiting_comma_reboot', 'waiting_jetson_reboot', 'receiver_required')):
    return  # Never promise automatic activation across a receiver-imposed barrier.
  if (not item or item['target'] != target or item['source_commit'] != pins().get(host_id(), (None,))[0]):
    if (item or target != catalog.effective_id() or host_id() != target) and target == desired():
      result.update(switch_pending=True, reboot_required=False)
    return
  if (item['state'] == 'failed' and item['reason'] != 'not_cached'
      and (item['reason'] == 'disconnected' or retry_requested(item)) and target == desired()):
    result.update(switch_pending=True, reboot_required=False)
    return
  target, state, reason = item['target'], item['state'], item['reason']
  if state == 'failed' and reason == 'not_cached' and source == item['source_commit'] and peer.get('pv5_ssd_v1') is True:
    state = 'waiting_ssd'
  proof = evidence(item)
  if state == 'requested' and fresh(proof, .5) and proof.get('state') in ('waiting_control', 'internal'):
    state = proof['state']
  summary = {'state': state, 'reason': reason, 'target': target, **running}
  if item.get('deferred') is True:
    summary['deferred'] = True
  if state == 'active':
    if summary.get('active') == target and source == item['source_commit']:
      result.update(effective=target, effective_name=catalog.catalog()[target]['name'], effective_noo=catalog.noo(target))
    else:
      summary.update(state='ready' if source else 'failed', reason='' if source else 'disconnected')
  result['live_switch'] = summary
  result['reboot_required'] = summary['state'] == 'failed' and summary['reason'] == 'not_cached'
