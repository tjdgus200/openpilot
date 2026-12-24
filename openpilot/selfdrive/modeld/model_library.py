"""Offroad model-library maintenance, separate from the inference loop."""
from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import time

from openpilot.common import big_model_catalog as C


@contextmanager
def delivery_lock():
  # Same lock as launch/background delivery; never remove a file being installed.
  path = Path('/tmp/big_model_update.lock') if os.name != 'nt' else C.storage() / '.delivery.lock'
  path.parent.mkdir(parents=True, exist_ok=True)
  with path.open('a') as f:
    if os.name != 'nt':
      import fcntl
      fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    yield


def protected_ids():
  protected = {C.effective_id(), C.preferences()['selected']}
  active = C.read_json(C.storage() / 'state.json').get('active') or {}
  if not isinstance(active, dict):
    # An unreadable active identity must never authorize cache cleanup.
    return set(C.catalog())
  protected.update(key for key, entry in C.catalog().items() if 'egpu' in entry and entry['egpu']['sha256'] == active.get('sha256'))
  # Never evict the base PKL or shared Parallax engine through an alias.
  if protected.intersection({'springbock', 'springbock-noo-v8'}):
    protected.update({'springbock', 'springbock-noo-v8'})
  return protected


def paths(key):
  item = C.catalog()[key].get('egpu')
  if item is None:
    return []
  stem, ext = os.path.splitext(item['filename'])
  model = C.storage() / f"{stem}-{item['sha256'][:16]}{ext}"
  return [model, model.with_suffix(model.suffix + '.part'), C.storage() / 'precompiled' / item['sha256']]


def unique_bytes(items):
  seen, total = set(), 0
  for item in items:
    for path in item.rglob('*') if item.is_dir() and not item.is_symlink() else [item]:
      if path.is_file() and not path.is_symlink():
        stat = path.stat()
        identity = (stat.st_dev, stat.st_ino)
        if identity not in seen:
          total += stat.st_size
          seen.add(identity)
  return total


@C.synchronized
def _remove_cache(key, offroad=None):
  if key not in C.catalog():
    raise ValueError('unknown model')
  with delivery_lock():
    if offroad is not None and not offroad():
      raise ValueError('offroad state changed')
    if key in protected_ids():
      raise ValueError('running, installed active or selected model is protected')
    root = C.storage().resolve()
    for path in paths(key):
      if not path.resolve().is_relative_to(root) or path.is_symlink():
        raise ValueError('model cache path escapes storage')
    for path in paths(key):
      if path.is_dir():
        shutil.rmtree(path)
      else:
        path.unlink(missing_ok=True)
    _SIZES.pop(key, None)
    queue = C.read_json(C.storage() / 'jetson-delete.json')
    keys = set(queue.get('models', [])) | {key}
    C.atomic_json(C.storage() / 'jetson-delete.json', {'models': sorted(keys)})


def reconcile_retired(params):
  """Apply reviewed catalog retirements only while actually offroad."""
  def offroad():
    return params.get_bool('IsOffroad') and not params.get_bool('IsOnroad')
  if not offroad():
    return []
  removed = []
  for key, entry in C.catalog().items():
    if entry.get('retired') is not True:
      continue
    if not offroad():
      break
    try:
      _remove_cache(key, offroad)
      removed.append(key)
    except (ValueError, OSError):
      # Running/selected/active or delivery busy: retry after transition.
      continue
  return removed


_SIZES = {}


def cached_bytes(key):
  now = time.monotonic()
  stamp, size = _SIZES.get(key, (None, 0))
  if stamp is None or now - stamp > 30:
    try:
      size = unique_bytes(paths(key))
    except OSError:
      # Inventory is supplementary; retry a failed scan on the next request.
      return None
    _SIZES[key] = (now, size)
  return size


@C.synchronized
def status():
  prefs, protected = C.preferences(), protected_ids()
  host = C.read_json(C.storage() / 'jetson-library.json')
  updated = host.get('updated')
  host_models = host.get('models')
  host_fresh = (
    host.get('boot') == C.boot_id()
    and isinstance(updated, (int, float)) and not isinstance(updated, bool)
    and 0 <= time.monotonic() - updated < 30
    and isinstance(host_models, dict)
  )
  queue = C.read_json(C.storage() / 'jetson-delete.json').get('models', [])
  if not isinstance(queue, list):
    queue = []
  rows = []
  for key, entry in C.available().items():
    sha = C.model_spec(key)['sha256']
    rows.append({'id': key, 'name': entry['name'], 'noo': C.noo(key),
                 'protected': key in protected, 'egpu_bytes': cached_bytes(key),
                 'download_bytes': entry['egpu']['size'] if 'egpu' in entry else C.model_spec(key)['nbytes'], 'jetson_sha256': sha,
                 'jetson_bytes': host_models.get(sha) if host_fresh else None,
                 'delete_pending': key in queue})
  internal, pending = C.internal_id(), C.internal_id(pending=True)
  boot = C.read_json(C.storage() / 'boot-selection.json')
  result = {'models': rows, 'effective': C.effective_id(), 'selected': prefs['selected'],
          'reboot_required': C.effective_id() != prefs['selected'], 'internal': C.INTERNAL[internal],
          'internal_models': C.INTERNAL, 'internal_noo': ['k-model'], 'internal_effective': internal, 'internal_selected': pending,
          'internal_failed': boot.get('boot') == C.boot_id() and boot.get('internal_failed') is True,
          'effective_name': C.catalog()[C.effective_id()]['name'], 'effective_noo': C.noo(C.effective_id()),
          'jetson_inventory_fresh': host_fresh}
  if result['internal_failed'] and boot.get('internal_failed_model') in ('scarab', 'k-model'):
    result['internal_failed_model'] = boot['internal_failed_model']
    reason = boot.get('internal_failure_reason')
    result['internal_failure_reason'] = reason if reason in C.INTERNAL_FAILURES else 'unknown'
  try:
    from openpilot.selfdrive.modeld.pv5_internal_model import status as internal_status
    internal = internal_status()
  except (ImportError, OSError, ValueError, TypeError):
    result['internal_error'] = 'internal_status_unavailable'
    internal = None
  if internal is not None:
    result['internal_model'] = internal
    choices = {m['id']: m['name'] for m in internal['models']}
    result['internal_models'] = {**C.INTERNAL, **choices}
    if result['internal_selected'] == 'cd210':
      result['internal_selected'] = internal['selected']
    if result['internal_effective'] == 'cd210':
      result['internal_effective'] = internal['effective']
      result['internal'] = choices.get(internal['effective'], 'CD210')
      result['internal_failed'] |= internal['state'] == 'fallback'
  from openpilot.common import pv5_live_switch
  pv5_live_switch.describe(result)
  if pv5_live_switch.Path('/TICI').is_file():
    from openpilot.selfdrive.modeld.jetlink import pv5_ssd
    pv5_ssd.describe(result)
  return result
