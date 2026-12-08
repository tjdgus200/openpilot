"""Provision the pinned South Korea basemap during offroad sessions."""
import hashlib
import os
import shutil
import stat
import time

from openpilot.selfdrive.navigation.local_tiles import PV5_BASEMAP_PATH, is_pv5, local_revision

ASSET_RELEASE = 'pv5-korea-basemap-20261206'
ASSET_URL = f'https://github.com/tjdgus200/openpilot/releases/download/{ASSET_RELEASE}/pv5-basemap.pmtiles'
ASSET_SIZE = 758_983_732
ASSET_SHA256 = 'cc81aba69d010df738eb2162c67bb44f9f1308ab07a6ee660f55c7bcc9561c19'
CHUNK_SIZE = 1024 * 1024
MIN_FREE_BYTES = 512 * 1024 * 1024
RETRY_SECONDS = 60
DEVICE_FRESH_NS = 1_500_000_000


class OffroadEnded(Exception):
  pass


def should_run(started, params, cp):
  if started or cp.notCar or not params.get_bool('IsOffroad') or local_revision(PV5_BASEMAP_PATH) is not None:
    return False
  if cp.carFingerprint or cp.brand:
    return cp.brand == 'hyundai' and cp.carFingerprint == 'KIA_PV5'
  current = params.get('CarParams')
  return is_pv5(current if current is not None else params.get('CarParamsPersistent'))


def download_allowed(sm, params):
  device = sm['deviceState']
  age = time.monotonic_ns() - sm.logMonoTime['deviceState']
  return (sm.valid['deviceState'] and 0 <= age < DEVICE_FRESH_NS and
          not device.started and not params.get_bool('IsOnroad') and params.get_bool('IsOffroad') and
          not device.networkMetered and str(device.networkType) != 'none')


def _download(stream, offset, check_offroad, get):
  headers = {'Accept-Encoding': 'identity'}
  if offset:
    headers['Range'] = f'bytes={offset}-'
  check_offroad()
  with get(ASSET_URL, headers=headers, stream=True, timeout=(8, 8)) as response:
    response.raise_for_status()
    check_offroad()
    if response.headers.get('Content-Encoding', 'identity').lower() != 'identity':
      raise ValueError('Unexpected basemap content encoding')
    if response.status_code == 200:
      # If the server ignores Range, restart on this full response.
      offset = 0
    elif (not offset or response.status_code != 206 or
          response.headers.get('Content-Range') != f'bytes {offset}-{ASSET_SIZE - 1}/{ASSET_SIZE}'):
      raise ValueError('Unexpected basemap content range')
    content_length = response.headers.get('Content-Length')
    if content_length is not None and int(content_length) != ASSET_SIZE - offset:
      raise ValueError('Unexpected basemap response size')
    stream.seek(offset)
    stream.truncate()
    for chunk in response.iter_content(chunk_size=CHUNK_SIZE):
      check_offroad()
      if offset + len(chunk) > ASSET_SIZE:
        raise ValueError('Basemap response exceeds pinned size')
      stream.write(chunk)
      offset += len(chunk)
    if offset != ASSET_SIZE:
      raise ValueError('Incomplete basemap response')


def install(path, check_offroad, get):
  import fcntl

  check_offroad()
  if local_revision(path) is not None:
    return False
  path.parent.mkdir(parents=True, exist_ok=True)
  partial = path.with_name(f'.{path.name}.{ASSET_RELEASE}.part')
  fd = os.open(partial, os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0), 0o600)
  with os.fdopen(fd, 'r+b') as stream:
    if not stat.S_ISREG(os.fstat(fd).st_mode):
      raise OSError('Basemap partial is not a regular file')
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    if local_revision(path) is not None:
      return False

    offset = os.fstat(fd).st_size
    if offset > ASSET_SIZE:
      stream.truncate(0)
      offset = 0
    if offset < ASSET_SIZE:
      if shutil.disk_usage(path.parent).free < ASSET_SIZE - offset + MIN_FREE_BYTES:
        raise OSError('Insufficient storage for PV5 basemap')
      _download(stream, offset, check_offroad, get)

    digest = hashlib.sha256()
    stream.seek(0)
    while chunk := stream.read(CHUNK_SIZE):
      check_offroad()
      digest.update(chunk)
    if os.fstat(fd).st_size != ASSET_SIZE or digest.hexdigest() != ASSET_SHA256:
      stream.truncate(0)
      raise ValueError('PV5 basemap size or SHA-256 mismatch')

    os.fsync(fd)
    check_offroad()
    # Atomic no-clobber publication, including a custom map installed during download.
    try:
      os.link(partial, path)
    except FileExistsError:
      partial.unlink()
      return False
    partial.unlink()
    if hasattr(os, 'O_DIRECTORY'):
      dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
      try:
        os.fsync(dir_fd)
      finally:
        os.close(dir_fd)
    return True


def main():
  import requests

  from openpilot.cereal import messaging
  from openpilot.common.params import Params
  from openpilot.common.swaglog import cloudlog

  params = Params()
  sm = messaging.SubMaster(['deviceState'], poll='deviceState')

  def check_offroad():
    sm.update(0)
    if not download_allowed(sm, params):
      raise OffroadEnded

  retry_at = 0.0
  try:
    while True:
      sm.update(1000)
      if not download_allowed(sm, params) or time.monotonic() < retry_at:
        continue
      try:
        if install(PV5_BASEMAP_PATH, check_offroad, requests.get):
          cloudlog.info('Installed the verified PV5 South Korea basemap')
        if local_revision(PV5_BASEMAP_PATH) is not None:
          return
      except OffroadEnded:
        continue
      except (OSError, ValueError, requests.RequestException) as exc:
        cloudlog.warning('PV5 basemap install deferred: %s', type(exc).__name__)
      retry_at = time.monotonic() + RETRY_SECONDS
  except KeyboardInterrupt:
    pass
