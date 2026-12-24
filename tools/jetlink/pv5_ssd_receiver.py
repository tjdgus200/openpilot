"""Parked physical USB staging for the local PV5 ONNX allowlist."""
import hashlib
import os
from pathlib import Path
import re
import stat
import struct
import time

CAPABILITY = 'pv5_ssd_v1'
REQUEST, RESPONSE = 0x4042, 0x4043
HEADER = struct.Struct('<32sQ')
CHUNK = 1 << 20
CHECK_BYTES = 8 << 20
RESERVE = 4 << 30
LEASE_SECONDS = 1.
TEMP = '.pv5-ssd-stage.part'


def pinned_models():
  from openpilot.common import big_model_catalog as catalog, pv5_live_switch
  entries = catalog.catalog()
  models = {}
  for key in pv5_live_switch.MODELS:
    if key not in entries or entries[key].get('retired') is True:
      raise ValueError('Incomplete PV5 model catalog')
    spec = catalog.model_spec(key)
    sha, size = spec['sha256'], spec['nbytes']
    if not re.fullmatch('[0-9a-f]{64}', sha) or type(size) is not int or not 0 < size <= 4 << 30:
      raise ValueError('Invalid local PV5 model identity')
    models[sha] = size
  if len({sha[:16] for sha in models}) != len(pv5_live_switch.MODELS):
    raise ValueError('Ambiguous PV5 cache names')
  return models


def nvme_cache(path, sys_root=Path('/sys/dev/block')):
  try:
    if not path.is_absolute() or path.resolve(strict=True) != path or not path.is_dir() or not os.access(path, os.W_OK):
      return False
    device = path.stat().st_dev
    block = (sys_root / f'{os.major(device)}:{os.minor(device)}').resolve(strict=True)
    return re.fullmatch(r'nvme[0-9]+n[0-9]+(?:p[0-9]+)?', block.name) is not None
  except (OSError, RuntimeError):
    return False


def offroad_not_contradicted():
  """The physical sender checks ignition-off Params; veto fresh onroad HUD evidence."""
  try:
    from hud_protocol import read_snapshot, snapshot_event_bytes
    snapshot = read_snapshot()
    if snapshot is None:
      return True
    received, record = snapshot
    now = time.monotonic()
    if not 0 <= now - received < .5:
      return True
    if record.get('params', {}).get('IsOnroad') == 'MQ==':
      return False
    from openpilot.cereal import log
    for name, field in (('deviceState', 'started'), ('carControl', 'enabled'), ('selfdriveState', 'active')):
      if name not in record.get('events', {}) or not record['valid'].get(name) or not record['alive'].get(name):
        continue
      age = record['sent'] - record['received'][name]
      if not 0 <= age < .5 or now - received + age >= .5:
        continue
      with log.Event.from_bytes(snapshot_event_bytes(record, name)) as event:
        if event.which() != name or getattr(getattr(event, name), field):
          return False
    return True
  except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError, ImportError):
    return False


def result(sha, state, offset=0):
  return {'sha256': sha, 'state': state, 'offset': offset}


def fingerprint(info):
  return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


class Receiver:
  def __init__(self, path, models, parked, clock=time.monotonic):
    self.path = path
    self.models = models
    self.parked = parked
    self.clock = clock
    self.directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    self.verified = {}
    self.sha = None
    self.stream = None
    self.upload = False
    self.offset = 0

  def _clear(self):
    try:
      if self.stream is not None:
        self.stream.close()
      if self.upload:
        os.unlink(TEMP, dir_fd=self.directory)
    except OSError:
      pass
    self.sha, self.stream, self.upload, self.offset = None, None, False, 0

  def close(self):
    self._clear()
    if self.directory is not None:
      os.close(self.directory)
      self.directory = None

  def _stat(self, name):
    try:
      info = os.stat(name, dir_fd=self.directory, follow_symlinks=False)
    except FileNotFoundError:
      return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
      raise ValueError('Invalid model cache entry')
    return info

  def _space(self, need):
    usage = os.fstatvfs(self.directory)
    return usage.f_bavail * usage.f_frsize >= RESERVE + need

  def _start(self, sha, name, info):
    self._clear()
    self.sha, self.digest = sha, hashlib.sha256()
    if info is None:
      # A prior power loss may leave a private partial file, never a model.
      if self._stat(TEMP) is not None:
        os.unlink(TEMP, dir_fd=self.directory)
      fd = os.open(TEMP, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                   0o600, dir_fd=self.directory)
      self.upload = True
      self.stream = os.fdopen(fd, 'wb', buffering=0)
      self.upload_stamp = fingerprint(os.fstat(self.stream.fileno()))
    else:
      fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.directory)
      self.stream = os.fdopen(fd, 'rb', buffering=0)
      self.check_stamp = fingerprint(info)

  def handle(self, payload, received, busy):
    sha = bytes(payload[:32]).hex() if len(payload) >= 32 else ''
    if not HEADER.size <= len(payload) <= HEADER.size + CHUNK or sha not in self.models:
      return result(sha, 'error')
    _, offset = HEADER.unpack_from(payload)
    data = memoryview(payload)[HEADER.size:]
    if (not data and offset != 0) or offset + len(data) > self.models[sha]:
      return result(sha, 'error')
    if not 0 <= self.clock() - received < LEASE_SECONDS:
      return result(sha, 'error')
    if busy or not self.parked():
      return result(sha, 'busy')
    try:
      if fingerprint(os.fstat(self.directory))[:2] != fingerprint(self.path.lstat())[:2]:
        raise ValueError('Cache directory changed')
      return self._accept(sha, offset, data, received)
    except (OSError, ValueError):
      self._clear()
      return result(sha, 'error')

  def _accept(self, sha, offset, data, received):
    size, name = self.models[sha], sha[:16] + '.onnx'
    info = self._stat(name)
    if data:
      if not self.upload or sha != self.sha or offset != self.offset:
        return result(sha, 'error')
      staged = self._stat(TEMP)
      if staged is None or fingerprint(staged) != self.upload_stamp or fingerprint(os.fstat(self.stream.fileno())) != self.upload_stamp:
        raise ValueError('Staging file changed')
      if not self._space(size - offset):
        self._clear()
        return result(sha, 'space')
      if self.stream.write(data) != len(data):
        raise OSError('Incomplete model write')
      self.upload_stamp = fingerprint(os.fstat(self.stream.fileno()))
      self.digest.update(data)
      self.offset += len(data)
      if self.offset < size:
        return result(sha, 'send', self.offset)
      if self.digest.hexdigest() != sha or os.fstat(self.stream.fileno()).st_size != size:
        raise ValueError('Model identity mismatch')
      os.fsync(self.stream.fileno())
      staged = self._stat(TEMP)
      if staged is None or fingerprint(staged) != self.upload_stamp:
        raise ValueError('Staging file changed')
      if not self.parked() or not 0 <= self.clock() - received < LEASE_SECONDS:
        self._clear()
        return result(sha, 'busy')
      self._stat(name)
      os.replace(TEMP, name, src_dir_fd=self.directory, dst_dir_fd=self.directory)
      self.upload = False
      self._clear()
      os.fsync(self.directory)
      published = self._stat(name)
      if published is None or fingerprint(published)[:3] != self.upload_stamp[:3]:
        raise ValueError('Published file changed')
      self.verified[sha] = fingerprint(published)
      return result(sha, 'ready', size)

    if info is not None and self.verified.get(sha) == fingerprint(info):
      return result(sha, 'ready', size)
    if self.upload and self.sha == sha:
      return result(sha, 'send', self.offset)
    if info is not None and info.st_size == size:
      stamp = fingerprint(info)
      if self.sha != sha or self.upload or self.check_stamp != stamp:
        self._start(sha, name, info)
      block = self.stream.read(min(CHECK_BYTES, size - self.offset))
      current = self._stat(name)
      if not block or current is None or fingerprint(os.fstat(self.stream.fileno())) != stamp or fingerprint(current) != stamp:
        raise ValueError('Cache file changed during verification')
      self.digest.update(block)
      self.offset += len(block)
      if self.offset < size:
        return result(sha, 'checking', self.offset)
      valid = self.digest.hexdigest() == sha
      self._clear()
      if valid:
        self.verified[sha] = stamp
        return result(sha, 'ready', size)
    if not self._space(size):
      self._clear()
      return result(sha, 'space')
    self._start(sha, name, None)
    return result(sha, 'send')
