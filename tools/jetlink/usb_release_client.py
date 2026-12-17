"""Comma-side hash-pinned asset download and stop-and-wait boot-gate USB upload."""
import hashlib
from http.client import IncompleteRead
import json
import os
from pathlib import Path
import re
import time
from urllib.error import HTTPError, URLError
import urllib.request

from tools.jetlink.usb_release import ACK, BEGIN, BEGIN_RESUME, BLOCK, CHECK, CHUNK, FINISH, HEADER, KINDS, NAMES, validate  # noqa: TID251


class PermissionLost(ConnectionError):
  """Stop file writes and wait in the same boot session for renewed permission."""


class DownloadUnavailable(ConnectionError):
  """A temporary HTTP failure, separate from a failed USB exchange."""


class UpdateError(ValueError):
  """Local category, independent of the receiver's free-form response."""
  def __init__(self, message, reason):
    super().__init__(message)
    self.failure_reason = reason


class RegistrationRejected(UpdateError):
  """The receiver replied in sequence and declined this registration."""


def require_permission(allowed):
  if not allowed():
    raise PermissionLost('USB update requires offroad or fresh Park/zero-speed state and USB connection')


KR_REGISTRY = ('https://raw.githubusercontent.com/bin9208/jetlink/af6e1411efbd6b182a9a1b9195c1f5bb9f9e9a32/'
               'JetlinkKit/Sources/JetlinkRegistry/Registry.swift')
KR_REGISTRY_HASH = '3a68db85f9ec12ff5a91ea4df812fdd8b629e4df1fb1776cc2cc23d71515a661'


def download_url(item, allowed):
  """Resolve the publisher's public KR v8 entry only on a cache miss."""
  if item['url'] != KR_REGISTRY:
    return item['url']
  require_permission(allowed)
  with urllib.request.urlopen(KR_REGISTRY, timeout=30) as response:
    data = response.read(65537)
    if response.url != KR_REGISTRY or hashlib.sha256(data).hexdigest() != KR_REGISTRY_HASH:
      raise ValueError('Invalid KR model registry')
  require_permission(allowed)
  entry = data.decode('utf-8').partition(item['sha256'])[2][:600]
  match = re.search(r'url: "(https://lunabox\.myqnapcloud\.com/share\.cgi\?[^"]+)"', entry)
  if not match or 'N16 KR v8 (carrot)' not in entry[:180]:
    raise ValueError('Missing KR model source')
  return match[1]


def asset(item, cache, allowed, progress=None):
  cache.mkdir(parents=True, exist_ok=True)
  path = cache / item['sha256']
  last = [None, 0.]
  def report(stage, count):
    now = time.monotonic()
    if progress is not None and (stage != last[0] or count in (0, item['size']) or now - last[1] >= .5):
      progress(stage, count)
      last[:] = [stage, now]
  def hash_file(file):
    digest, count = hashlib.sha256(), 0
    report('checking_files', count)
    with file.open('rb') as stream:
      while data := stream.read(1 << 20):
        require_permission(allowed)
        digest.update(data)
        count += len(data)
        report('checking_files', count)
    return digest, count

  size = item['size']
  if path.is_file() and path.stat().st_size == size:
    digest, count = hash_file(path)
    if count == size and digest.hexdigest() == item['sha256']:
      return path
  if item['url'].startswith('https://offline.invalid/'):
    raise UpdateError('Missing or corrupt offline Jetson asset', 'cache')
  partial = path.with_suffix('.part')
  if partial.is_symlink():
    raise UpdateError('Invalid partial USB update asset', 'cache')
  keep_partial = False
  try:
    require_permission(allowed)
    digest, count = hashlib.sha256(), 0
    if partial.is_file() and 0 < partial.stat().st_size <= size:
      digest, count = hash_file(partial)
      if count == size and digest.hexdigest() == item['sha256']:
        require_permission(allowed)
        with partial.open('r+b') as output:
          os.fsync(output.fileno())
        os.replace(partial, path)
        return path
      if not 0 < count < size:
        partial.unlink()
        digest, count = hashlib.sha256(), 0
    request = download_url(item, allowed)
    if count:
      request = urllib.request.Request(request, headers={'Range': f'bytes={count}-', 'Accept-Encoding': 'identity'})
    report('connecting_download', count)
    with urllib.request.urlopen(request, timeout=30) as source:
      if not source.url.startswith('https://'):
        raise UpdateError('Insecure asset redirect', 'download_http')
      if count:
        if source.status == 200:
          # Servers without Range support can return the whole object.
          digest, count = hashlib.sha256(), 0
        elif source.status != 206 or source.headers.get('Content-Range') != f'bytes {count}-{size - 1}/{size}':
          raise UpdateError('Invalid USB update download range', 'download_http')
      with partial.open('ab' if count else 'wb') as output:
        # HTTPResponse.read() fills the entire block before returning. Report
        # bytes as they arrive and recheck permission even on a slow response.
        while data := source.read1(BLOCK):
          require_permission(allowed)
          count += len(data)
          if count > size:
            raise UpdateError('Oversized USB update asset', 'download_http')
          digest.update(data)
          output.write(data)
          report('downloading', count)
        output.flush()
        os.fsync(output.fileno())
    if count != size:
      raise ConnectionError('USB update download interrupted before expected size')
    if digest.hexdigest() != item['sha256']:
      raise UpdateError('USB update download hash mismatch', 'download_hash')
    require_permission(allowed)
    os.replace(partial, path)
    return path
  except (ConnectionError, TimeoutError, URLError, IncompleteRead) as error:
    retryable = not isinstance(error, HTTPError) or error.code in (408, 429) or 500 <= error.code < 600
    keep_partial = retryable and partial.is_file() and 0 < partial.stat().st_size <= size
    if retryable and not isinstance(error, PermissionLost):
      raise DownloadUnavailable('USB update download temporarily unavailable') from None
    raise
  finally:
    if not keep_partial:
      partial.unlink(missing_ok=True)


def exchange(client, kind, payload, allowed, raw=False, timeout=30):
  require_permission(allowed)
  seq = client._next_seq()
  client.t.send(kind, seq, [payload if raw else json.dumps(payload).encode()], timeout=timeout)
  response = client.t.recv(timeout=timeout)
  if response.msg_type != ACK or response.seq != seq or len(response.payload) > 65536:
    raise UpdateError('Unexpected USB update acknowledgement', 'usb_ack')
  try:
    value = json.loads(bytes(response.payload))
  except ValueError:
    raise UpdateError('Invalid USB update acknowledgement', 'usb_ack') from None
  if not isinstance(value, dict):
    raise UpdateError('Invalid USB update acknowledgement', 'usb_ack')
  if value.get('ok') is not True:
    stage = {BEGIN: 'begin', BEGIN_RESUME: 'begin', CHECK: 'check', CHUNK: 'transfer', FINISH: 'verify'}[kind]
    reason = {CHECK: 'usb_check', BEGIN: 'usb_begin', BEGIN_RESUME: 'usb_begin', CHUNK: 'usb_chunk', FINISH: 'usb_finish'}
    # Keep the legacy exception type for optional-source fallback, but a
    # malformed acknowledgement is not evidence of explicit refusal.
    category = reason[kind] if value.get('ok') is False else 'usb_ack'
    raise RegistrationRejected(f'Jetson rejected USB update [{stage}]', category)
  return value


def available(client, manifest, connected):
  """Read-only check; a matching current commit alone is not registration."""
  validate(manifest)
  return exchange(client, CHECK, manifest, connected, timeout=120).get('complete') is True


def upload(client, manifest, cache, allowed, progress, *, resume=False, prepare_asset=None):
  validate(manifest)
  def request(kind, payload, **kwargs):
    require_permission(allowed)
    return exchange(client, kind, payload, allowed, **kwargs)
  # An already registered package needs no network. BEGIN cannot activate it.
  progress('checking_usb', None)
  result = request(BEGIN_RESUME if resume else BEGIN, manifest, timeout=120)
  if result.get('complete') is True:
    return
  sizes = [manifest[k]['size'] for k in KINDS]
  offsets = result.get('offsets') if resume else [0] * len(KINDS)
  if (not isinstance(offsets, list) or len(offsets) != len(sizes) or
      any(type(offset) is not int or not 0 <= offset <= size for offset, size in zip(offsets, sizes, strict=True))):
    raise UpdateError('Invalid USB resume offsets', 'usb_ack')
  total, sent, prepared = sum(sizes), sum(offsets), 0
  paths = []
  # Never leave the receiver between bundle/model while fetching a large model.
  # Verified cached files still get hash checks; registered packages use BEGIN only.
  prepare_asset = prepare_asset or asset
  for kind, size, offset in zip(KINDS, sizes, offsets, strict=True):
    paths.append(None if offset == size else prepare_asset(manifest[kind], Path(cache), allowed,
                                                  progress=lambda stage, count, base=prepared: progress(stage, (base + count) / total)))
    prepared += size
  progress('transferring', sent / total)
  for index, (path, offset, size) in enumerate(zip(paths, offsets, sizes, strict=True)):
    if path is None:
      continue
    with path.open('rb') as source:
      source.seek(offset)
      while data := source.read(BLOCK):
        result = request(CHUNK, HEADER.pack(index, offset) + data, raw=True)
        offset += len(data)
        sent += len(data)
        if result.get('index') != index or result.get('offset') != offset:
          raise UpdateError('USB acknowledgement offset mismatch', 'usb_ack')
        progress('transferring', sent / total)
    if offset != size:
      raise UpdateError('Cached USB asset changed during transfer: ' + NAMES[index], 'cache')
  progress('verifying', 1.)
  if request(FINISH, {}, timeout=120).get('complete') is not True:
    raise UpdateError('USB update registration incomplete', 'usb_incomplete')
