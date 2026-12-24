"""PV5 model files only. The running engine, boot pin and TensorRT plans are untouched.

The existing offroad maintenance pass fetches one verified asset. The sole
USB owner sends one bounded block per idle turn. Neither modeld nor the USB
owner waits on HTTPS, and a fresh receiver session rechecks the SSD.
"""
import json
from pathlib import Path
import re
import secrets
import shutil
import struct
import time

from openpilot.common import big_model_catalog as catalog, pv5_live_switch as live
from openpilot.selfdrive.modeld.jetlink import pv5_profile

CAPABILITY = 'pv5_ssd_v1'
REQUEST, RESPONSE = 0x4042, 0x4043
HEADER = struct.Struct('<32sQ')
CHUNK = 1 << 20
RESERVE = 4 << 30
SPOOL = Path('/data/jetson-usb-cache/pv5-ssd')
STATUS = 'pv5-ssd.json'
DOWNLOAD = 'pv5-ssd-download.json'
STATES = ('waiting', 'checking', 'downloading', 'sending', 'ready', 'busy', 'space', 'error')


def offroad(params):
  return params.get_bool('IsOffroad') and not params.get_bool('IsOnroad')


def _session():
  status = live.read(STATUS)
  if not live.fresh(status, 3.) or status.get('state') not in STATES:
    return {}
  link = live.read(live.STATUS)
  peer = link.get('peer')
  if (not isinstance(peer, dict) or peer.get(CAPABILITY) is not True or not status.get('source')
      or peer.get('carrot_source_commit') != status['source'] or link.get('transport') != 'usb'
      or link.get('state') != 'ready' or not live.fresh(link, 3.)):
    return {}
  return status


def describe(result):
  status = _session()
  if status and type(status.get('ready')) is int and 0 <= status['ready'] <= len(live.MODELS):
    result['jetson_ssd'] = dict(ready=status['ready'], total=len(live.MODELS), state=status['state'])


def fetch_one(params):
  """Run in the existing offroad library thread, outside both the picker and USB locks."""
  if not offroad(params):
    return
  status = _session()
  key, ticket = status.get('key'), status.get('ticket')
  if (status.get('state') not in ('waiting', 'downloading')
      or not isinstance(ticket, str) or not re.fullmatch('[0-9a-f]{32}', ticket)
      or not isinstance(key, str) or key not in live.pins()
      or live.local_override() or not catalog.last_vehicle_is_pv5() or live.eligible() != status['source']):
    return
  previous = live.read(DOWNLOAD)
  if previous.get('ticket') == ticket and previous.get('state') == 'available':
    return
  from tools.jetlink.usb_release_client import asset, PermissionLost, UpdateError  # noqa: TID251

  def report(state):
    catalog.atomic_json(live.ROOT / DOWNLOAD, dict(ticket=ticket, state=state))

  def allowed():
    current = live.read(STATUS)
    return (offroad(params) and current.get('ticket') == ticket and current.get('key') == key
            and current.get('source') == status['source'] and live.fresh(current, 3.)
            and current.get('state') in ('waiting', 'downloading'))

  try:
    model = pv5_profile.verified(key)['model']
    if not allowed():
      return
    SPOOL.mkdir(parents=True, exist_ok=True)
    path = SPOOL / model['sha256']
    if SPOOL.resolve() != SPOOL or path.is_symlink():
      raise ValueError('Invalid PV5 download directory')
    if shutil.disk_usage(SPOOL).free < RESERVE + model['size']:
      # Use the downloader's cache-only mode to hash the existing file without
      # allocating a replacement if it is missing or corrupt.
      try:
        asset(dict(model, url='https://offline.invalid/'), SPOOL, allowed)
      except UpdateError as exc:
        if exc.failure_reason != 'cache':
          raise
        if allowed():
          report('no_space')
        return
    else:
      report('downloading')
      asset(model, SPOOL, allowed)
    if allowed():
      report('available')
  except PermissionLost:
    report('waiting')
  except (OSError, ValueError, KeyError, TypeError):
    report('error')


class Stager:
  """One negotiated physical USB session. No file transfers while onroad."""
  def __init__(self, source):
    self.source = source
    self.models = {key: pv5_profile.verified(key)['model'] for key in live.MODELS}
    self.todo = list(self.models)
    self.ready = set()
    self.key = self.ticket = None
    self.offset = None
    self.last_status = self.retry = self.recheck = 0.
    self.phase = None

  @classmethod
  def connect(cls, peer):
    if peer.get(CAPABILITY) is not True or peer.get('carrot_host') != 'jetson' or peer.get('carrot_internal_update_v1') is not True:
      return None
    try:
      source = peer['carrot_source_commit']
      if (live.local_override() or live.host_id() not in live.pins() or source != live.pins()[live.host_id()][0]
          or set(live.pins()) != set(live.MODELS) or not catalog.last_vehicle_is_pv5()):
        return None
      return cls(source)
    except (OSError, ValueError, KeyError, TypeError):
      return None

  def status(self, phase):
    now = time.monotonic()
    if self.phase != phase or now - self.last_status >= 1.:
      try:
        catalog.atomic_json(live.ROOT / STATUS, dict(state=phase, updated=now, source=self.source, ready=len(self.ready),
                                                   key=self.key, ticket=self.ticket))
      except OSError:
        return  # A missing status pauses the downloader. Keep the USB owner usable.
      self.phase, self.last_status = phase, now

  def advance(self, success):
    key, self.key = self.key, None
    self.ticket = self.offset = None
    if success:
      self.ready.add(key)
      self.status('ready' if len(self.ready) == len(self.models) else 'checking')
    else:
      self.ready.discard(key)
      self.todo.append(key)
      self.retry = time.monotonic() + 30.
      self.status('error')

  def idle(self, client, params):
    now = time.monotonic()
    if not offroad(params):
      if self.phase is not None:
        self.ticket = self.offset = None
        self.retry = 0.
        self.status('paused')
        self.phase = None
      return
    from jetlink.transport.base import LinkError
    try:
      if now < self.retry:
        self.status(self.phase or 'waiting')
        return
      if self.key is None:
        if not self.todo:
          # Recheck fingerprints occasionally. The receiver rehashes changed files.
          if now < self.recheck:
            self.status('ready')
            return
          self.todo = list(self.models)
          self.recheck = now + 300.
        selected = catalog.preferences()['selected']
        self.key = self.todo.pop(self.todo.index(selected) if selected in self.todo else 0)
        self.offset = self.ticket = None
      self.transfer(client, params)
    except LinkError:
      # A partial USB frame cannot be reused by the next inference or HUD request.
      raise
    except (ValueError, KeyError, TypeError, OSError):
      if self.key is not None:
        self.advance(False)
      else:
        self.retry = now + 30.

  def transfer(self, client, params):
    model = self.models[self.key]
    sha, size = model['sha256'], model['size']
    path = SPOOL / sha
    data = b''
    if self.offset is not None:
      if self.ticket is None:
        self.ticket = secrets.token_hex(16)
        self.status('waiting')
        return
      download = live.read(DOWNLOAD)
      state = download.get('state') if download.get('ticket') == self.ticket else None
      if state in ('error', 'no_space'):
        self.advance(False)
        return
      if state != 'available':
        self.status('downloading' if state == 'downloading' else 'waiting')
        return
      if SPOOL.resolve() != SPOOL or path.is_symlink() or not path.is_file() or path.stat().st_size != size:
        raise ValueError('Staged asset unavailable')
      with path.open('rb') as stream:
        stream.seek(self.offset)
        data = stream.read(min(CHUNK, size - self.offset))
      if not data:
        raise ValueError('Short SSD upload')
    if not offroad(params):
      return
    seq = client._next_seq()
    header = HEADER.pack(bytes.fromhex(sha), self.offset or 0)
    client.t.send(REQUEST, seq, (header, data) if data else (header,), timeout=2.)
    response = client._expect(RESPONSE, seq, 3.)
    if len(response.payload) > 512:
      raise ValueError('Oversize SSD reply')
    reply = json.loads(bytes(response.payload))
    if not isinstance(reply, dict) or reply.get('sha256') != sha:
      raise ValueError('Wrong SSD reply')
    state, offset = reply.get('state'), reply.get('offset')
    if type(offset) is not int or not 0 <= offset <= size:
      raise ValueError('Invalid SSD offset')
    if state in ('busy', 'space'):
      self.offset = None
      self.retry = time.monotonic() + (2. if state == 'busy' else 60.)
      self.status(state)
      return
    if data and offset != self.offset + len(data):
      raise ValueError('Unexpected SSD write offset')
    if state == 'ready' and offset == size:
      key = self.key
      self.advance(True)
      if not self.todo:
        self.recheck = time.monotonic() + 300.
      # The private spool is disposable only after a verified receiver ACK.
      if data and not path.is_symlink():
        path.unlink(missing_ok=True)
      item = live.request()
      if item and item['target'] == key and item['reason'] == 'not_cached':
        live.reconcile(cached=key)
    elif state == 'checking' and not data:
      self.ready.discard(self.key)
      self.status('checking')
    elif state == 'send' and offset < size:
      self.ready.discard(self.key)
      self.offset = offset
      if self.ticket is None:
        self.ticket = secrets.token_hex(16)
      self.status('sending' if data else 'waiting')
    else:
      raise ValueError('Model storage declined')
