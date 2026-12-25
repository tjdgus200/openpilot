"""Mapbox Streets v8 tiles for the same CPU road renderer; no extra GL/GPU work."""
import gzip
import io
import os
import time
import zlib

import requests


MAX_TILE_BYTES = 1024 * 1024


def raw_mapbox_token(params):
  return os.environ.get('MAPBOX_TOKEN') or params.get('MapboxPublicKey') or ''


def mapbox_access_token(params, *, pv5, raw=None):
  token = raw_mapbox_token(params) if raw is None else raw
  if pv5 and token and not token.strip() and os.environ.get('MAPBOX_TOKEN'):
    token = params.get('MapboxPublicKey') or ''
  if isinstance(token, bytes):
    token = token.decode('utf-8', errors='ignore' if pv5 else 'strict')
  return token.strip() if pv5 else token


class MapboxTransientError(OSError):
  """A PV5 Mapbox request can be retried without discarding cached tiles."""


class MapboxTiles:
  min_zoom, max_zoom = 0, 16

  def __init__(self, token, *, pv5=False):
    self.pv5 = pv5
    self.token = token.strip() if pv5 else token
    self.session = requests.Session()

  def get(self, zoom, x, y):
    url = f'https://api.mapbox.com/v4/mapbox.mapbox-streets-v8/{zoom}/{x}/{y}.mvt'
    try:
      started = time.monotonic()
      with self.session.get(url, params={'access_token': self.token}, timeout=(3, 5), stream=True) as response:
        if self.pv5 and response.status_code == 404:
          # Mapbox Streets v8 returns 404 for empty tiles (e.g., water or areas with no vector features).
          return b''
        response.raise_for_status()
        body = bytearray()
        for chunk in response.iter_content(65536):
          body.extend(chunk)
          if len(body) > MAX_TILE_BYTES or time.monotonic() - started > 8:
            raise OSError('Map tile response exceeds limits')
        data = bytes(body)
        if self.pv5 and data[:2] == b'\x1f\x8b':
          try:
            # Bound the decoded allocation too, including concatenated gzip members.
            with gzip.GzipFile(fileobj=io.BytesIO(data)) as compressed:
              data = compressed.read(MAX_TILE_BYTES + 1)
          except (OSError, EOFError, zlib.error):
            raise OSError('Mapbox tiles unavailable') from None
          if len(data) > MAX_TILE_BYTES:
            raise OSError('Map tile response exceeds limits')
        return data
    except requests.RequestException as exc:
      # requests errors can contain the private access-token query string.
      status = getattr(exc.response, "status_code", None) or 0
      network_failure = (isinstance(exc, (requests.Timeout, requests.ConnectionError)) and
                         not isinstance(exc, (requests.exceptions.SSLError, requests.exceptions.ProxyError)))
      if self.pv5 and (500 <= status < 600 or (exc.response is None and network_failure)):
        raise MapboxTransientError('Mapbox tiles unavailable') from None
      raise OSError('Mapbox tiles unavailable') from None

  def close(self):
    self.session.close()
