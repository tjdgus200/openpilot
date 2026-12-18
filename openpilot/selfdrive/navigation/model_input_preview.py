"""Local display snapshot of the navigation tensors used by successful Jetson inference."""
import json
import math
import os
from pathlib import Path
import struct
import tempfile
import time

import numpy as np

PREVIEW_PARAM = 'Pv5ModelNavMapPreview'
LAYOUT_PARAM = 'Pv5CommaDrivingView'
INFO_ONLY_LAYOUT = 5
STATUS_PATH = Path('/dev/shm/carrot-n16-input-status.json')
PREVIEW_PATH = Path('/dev/shm/carrot-n16-input-map.bin')
STATUS_TTL_NS = 750_000_000
PUBLISH_INTERVAL_NS = 250_000_000
PREVIEW_HEADER = struct.Struct('<Q')
MAP_SIZE = 256 * 256


def _replace(path, data):
  with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
    temporary = output.name
    try:
      output.write(data)
      output.close()
      os.replace(temporary, path)
    finally:
      Path(temporary).unlink(missing_ok=True)


def read_status(*, now_ns=None, path=STATUS_PATH):
  now_ns = time.monotonic_ns() if now_ns is None else now_ns
  try:
    with path.open('rb') as source:
      status = json.loads(source.read(1024))
    updated, expiry = status['updated_ns'], status['expires_ns']
    image, map_expiry = status['map_image_ns'], status['map_expires_ns']
    command, distance = status['command'], status['distance_m']
    navigation_valid = (
      (status['navigation_state'] == 'zero' and command is None and distance is None)
      or (status['navigation_state'] == 'command' and type(command) is int and 0 < command < 47
          and type(distance) in (float, int) and math.isfinite(distance) and distance >= 0))
    if (status['backend'] == 'jetson' and all(type(value) is int for value in (updated, expiry, image, map_expiry))
        and 0 < image <= updated <= now_ns < expiry <= updated + STATUS_TTL_NS
        and image < map_expiry <= expiry and status['map_state'] in ('blank', 'ready')
        and type(status['preview']) is bool and (not status['preview'] or status['map_state'] == 'ready')
        and navigation_valid):
      return status
  except (OSError, ValueError, TypeError, KeyError, OverflowError):
    pass
  return None


def read_preview(status, *, now_ns=None, path=PREVIEW_PATH):
  now_ns = time.monotonic_ns() if now_ns is None else now_ns
  try:
    image_ns = status['map_image_ns']
    if (status['preview'] is not True or status['map_state'] != 'ready'
        or not 0 < image_ns <= status['updated_ns'] <= now_ns < min(status['map_expires_ns'], status['expires_ns'])):
      return None
    with path.open('rb') as source:
      data = source.read(PREVIEW_HEADER.size + MAP_SIZE + 1)
    if len(data) == PREVIEW_HEADER.size + MAP_SIZE and PREVIEW_HEADER.unpack_from(data)[0] == image_ns:
      return data[PREVIEW_HEADER.size:]
  except (OSError, ValueError, TypeError, KeyError):
    pass
  return None


class JetsonNavInputPreview:
  def __init__(self, spec, params, *, status_path=STATUS_PATH, preview_path=PREVIEW_PATH):
    self.params = params
    self.status_path = status_path
    self.preview_path = preview_path
    self.next_sample = 0
    self.preview_image_ns = 0
    self.preview_requested = False
    offset = 0
    inputs = {}
    for name, shape in spec.packed_shapes.items():
      end = offset + math.prod(shape)
      inputs[name] = slice(offset, end)
      offset = end
    self.map_slice = inputs['nav_map']
    self.navigation_slice = inputs['navigation']

  def due(self, now_ns):
    if now_ns < self.next_sample:
      return False
    self.next_sample = now_ns + PUBLISH_INTERVAL_NS
    return True

  def sample(self, packed, frame_ns, now_ns, *, shared_nav=None, inline_map=None, deferred_cache=None, metadata=None):
    # Runs after reporting the successful result. Shared inputs come from
    # immutable submitted bytes, since the model can already reuse its slot.
    nav = packed[self.navigation_slice] if shared_nav is None else shared_nav
    command = int(np.argmax(nav[:-1])) if nav[:-1].any() else None
    if deferred_cache is not None:
      pixels = np.frombuffer(deferred_cache['pixels'], dtype=np.uint8)
    elif type(inline_map) is bool:
      pixels = None
    elif inline_map is not None:
      data, compact = inline_map
      pixels = np.frombuffer(data, dtype=np.uint8 if compact else np.float32)
    else:
      pixels = packed[self.map_slice]
    map_ready = inline_map if pixels is None else bool(pixels.any())
    image_ns = frame_ns
    expires_ns = now_ns + STATUS_TTL_NS
    map_expires_ns = expires_ns
    if deferred_cache is not None:
      metadata = deferred_cache['meta']
    if metadata and metadata[1] > 0:
      image_ns = min(frame_ns, metadata[1])
      map_expires_ns = min(expires_ns, metadata[2])

    preview = self.preview_requested and pixels is not None and map_ready and now_ns < map_expires_ns
    preview_bytes = None
    if preview and self.preview_image_ns != image_ns:
      preview_bytes = (deferred_cache['pixels'] if deferred_cache is not None
                       else pixels.astype(np.uint8).tobytes())
    return {
      'backend': 'jetson',
      'updated_ns': now_ns,
      'expires_ns': expires_ns,
      'map_state': 'ready' if map_ready else 'blank',
      'map_image_ns': image_ns,
      'map_expires_ns': map_expires_ns,
      'navigation_state': 'command' if command is not None else 'zero',
      'command': command,
      'distance_m': float(nav[-1]) * 100 if command is not None else None,
      'preview': preview,
    }, preview_bytes

  def publish(self, sample):
    status, pixels = sample
    try:
      self.preview_requested = (self.params.get_bool(PREVIEW_PARAM)
                                and self.params.get_int(LAYOUT_PARAM) in range(INFO_ONLY_LAYOUT + 1))
    except Exception:
      # An older native Params build may not know the new optional setting.
      self.preview_requested = False
    status['preview'] &= self.preview_requested
    try:
      if status['preview'] and pixels is not None:
        image_ns = status['map_image_ns']
        _replace(self.preview_path, PREVIEW_HEADER.pack(image_ns) + pixels)
        self.preview_image_ns = image_ns
      elif not status['preview'] and self.preview_image_ns:
        self.preview_path.unlink(missing_ok=True)
        self.preview_image_ns = 0
      _replace(self.status_path, json.dumps(status, separators=(',', ':')).encode())
    except OSError:
      # Diagnostics are expendable. The reader expires an older snapshot.
      pass

  def close(self):
    for path in (self.status_path, self.preview_path):
      try:
        path.unlink(missing_ok=True)
      except OSError:
        pass
