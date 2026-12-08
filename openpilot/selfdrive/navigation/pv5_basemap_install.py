"""Provision the pinned South Korea basemap for real PV5 vehicles."""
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


def should_run(_started, params, cp):
  if cp.notCar or local_revision(PV5_BASEMAP_PATH) is not None:
    return False
  if cp.carFingerprint or cp.brand:
    return cp.brand == 'hyundai' and cp.carFingerprint == 'KIA_PV5'
  current = params.get('CarParams')
  return is_pv5(current if current is not None else params.get('CarParamsPersistent'))


def _download(stream, offset, get):
  headers = {'Accept-Encoding': 'identity'}
  if offset:
    headers['Range'] = f'bytes={offset}-'
  with get(ASSET_URL, headers=headers, stream=True, timeout=(8, 8)) as response:
    response.raise_for_status()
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
      if offset + len(chunk) > ASSET_SIZE:
        raise ValueError('Basemap response exceeds pinned size')
      stream.write(chunk)
      offset += len(chunk)
    if offset != ASSET_SIZE:
      raise ValueError('Incomplete basemap response')


def install(path, get):
  import fcntl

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
      _download(stream, offset, get)

    digest = hashlib.sha256()
    stream.seek(0)
    while chunk := stream.read(CHUNK_SIZE):
      digest.update(chunk)
    if os.fstat(fd).st_size != ASSET_SIZE or digest.hexdigest() != ASSET_SHA256:
      stream.truncate(0)
      raise ValueError('PV5 basemap size or SHA-256 mismatch')

    os.fsync(fd)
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

  from openpilot.common.swaglog import cloudlog

  os.nice(15)
  try:
    while True:
      try:
        if install(PV5_BASEMAP_PATH, requests.get):
          cloudlog.info('Installed the verified PV5 South Korea basemap')
        return
      except (OSError, ValueError, requests.RequestException) as exc:
        cloudlog.warning('PV5 basemap install failed: %s', type(exc).__name__)
        time.sleep(RETRY_SECONDS)
  except KeyboardInterrupt:
    pass
