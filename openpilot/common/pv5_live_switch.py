"""Boot-local PV5 model handoff. No change to the installed USB release or its boot pin.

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
# Runtime, Jetlink transport and cache implementation verified across this
# set of eight HVAC hosts and the Impala extension with the same shared bytes.
# Bind each model to its reviewed index. Never accept a new bundle by name alone.
FAMILY = 'pv5-host-1855-5741b23880a0b5a0f4cc9602d84984cf9d236394a57fbb25711412b3073cceed.json'
IMPALA_INDEX = 'pv5-host-366-0617099772f0a11426b4f4f19f22dc7e7ab2aa1895c347d248c0bc6ec510e59a.json'
MODELS = ('n16', 'flip-flop', 'ctv3m', 'light-speed', 'light-speed-2', 'fairy-tale-v1-1', 'n16-kr-v8', 'springbok', 'impala')


@lru_cache(maxsize=1)
def pins():
  result = {}
  for key in MODELS:
    value = catalog.usb_release(key)
    expected = IMPALA_INDEX if key == 'impala' else FAMILY
    if (value and value['bundle']['url'].rsplit('/', 1)[-1] == expected
        and value['profile'].startswith('jetson-pv5-')):
      result[key] = (value['source_commit'], value['model']['sha256'])
  return result


def read(name):
  return catalog.read_json(ROOT / name)


def fresh(record, ttl):
  stamp = record.get('updated')
  return type(stamp) in (float, int) and 0 <= time.monotonic() - stamp < ttl


def eligible():
  """Only a ready, identified physical PV5 USB session can start a switch."""
  status = read(STATUS)
  peer = status.get('peer')
  if (status.get('state') != 'ready' or not fresh(status, 3.) or status.get('transport') != 'usb'
      or not isinstance(peer, dict) or peer.get('carrot_host') != 'jetson'
      or peer.get('carrot_internal_update_v1') is not True or peer.get('loaded') != status.get('sha256')
      or not catalog.last_vehicle_is_pv5()):
    return None
  host = pins().get(catalog.effective_id())
  if host and host[0] == peer.get('carrot_source_commit') and any(pin[1] == status['sha256'] for pin in pins().values()):
    return host[0]
  return None


def selection(key):
  """Called inside the existing picker lock. A normal reboot still uses preferences."""
  if not Path('/TICI').is_file():
    return None
  previous = request()
  if (previous and previous['state'] in ('requested', 'loading', 'ready')
      and previous['source_commit'] == pins().get(catalog.effective_id(), (None,))[0]):
    if previous['target'] == key:
      return None
    if previous['state'] == 'loading':
      raise ValueError('Jetson is still preparing the previous model')
    if key not in MODELS or eligible() is None or key not in pins():
      raise ValueError('Wait for the current Jetson switch before saving a boot-only selection')
  if key not in MODELS:
    return None
  source = eligible()
  if source is None or key not in pins():
    return None
  if key == catalog.effective_id() and previous is None:
    return None
  return dict(token=secrets.token_hex(16), target=key, source_commit=source,
              sha256=pins()[key][1], updated=time.monotonic())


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
  source = eligible()
  item = request()
  if source:
    result['live_switch_models'] = list(pins())
  if not item or item['target'] != result['selected']:
    return
  target, state, reason = item['target'], item['state'], item['reason']
  proof = evidence(item)
  if state == 'requested' and fresh(proof, .5) and proof.get('state') in ('waiting_control', 'internal'):
    state = proof['state']
  runtime = read('carrot-jetlink-model.json')
  summary = {'state': state, 'reason': reason, 'target': target}
  if fresh(runtime, 3.):
    if runtime.get('active') is True:
      current = next((key for key, (_, sha) in pins().items() if sha == runtime.get('sha256')), None)
      if current:
        summary.update(backend='jetson', active=current)
    elif runtime.get('active') is False:
      summary.update(backend='internal')
      if result.get('internal_effective'):
        summary.update(active=result['internal_effective'])
  if state == 'active':
    if summary.get('active') == target and source == item['source_commit']:
      result.update(effective=target, effective_name=catalog.catalog()[target]['name'], effective_noo=catalog.noo(target))
    else:
      summary.update(state='ready' if source else 'failed', reason='' if source else 'disconnected')
  result['live_switch'] = summary
  result['reboot_required'] = summary['state'] == 'failed' and summary['reason'] == 'not_cached'
