"""Shared feedback files for automatic physical indicators and the native hold lease."""
import json
import math
import os
import time
from pathlib import Path
import uuid

_RUNTIME = Path('/dev/shm/carrot-indicator')
HOLD_PATH = _RUNTIME / 'physical-hold.json'
BOUNDARY_PATH = _RUNTIME / 'boundary-indicator.json'
FINGERPRINT = 'HYUNDAI_IONIQ_5_PE'


def read_json(path, default=None):
  try:
    return json.loads(Path(path).read_text(encoding='utf-8'))
  except (OSError, ValueError):
    return default


def atomic_json(path, value):
  path = Path(path)
  path.parent.mkdir(parents=True, exist_ok=True)
  temporary = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
  try:
    with temporary.open('x', encoding='utf-8') as f:
      os.chmod(temporary, 0o600)
      json.dump(value, f, ensure_ascii=False)
      f.flush()
    os.replace(temporary, path)
  finally:
    temporary.unlink(missing_ok=True)


def lease_value(value, now):
  stamp = value.get('stamp')
  if (type(stamp) not in (int, float) or not math.isfinite(stamp) or not 0 <= now-stamp < .35 or
      value.get('fingerprint') != FINGERPRINT or value.get('mode') not in (1, 2)):
    return 1 if value.get('override') is True and type(stamp) in (int,float) and 0 <= now-stamp < 1.35 else 0
  if value.get('override') is not True:
    return 0
  return {'left':2, 'right':3}.get(value.get('direction'), 1)


class HoldReader:
  def __init__(self, fingerprint, params, path=HOLD_PATH):
    self.supported = fingerprint == FINGERPRINT
    self.params, self.path = params, path
    self.next_mode = self.next_read = 0.
    self.mode, self.value = 0, {}

  def read(self, can_valid, now=None):
    if not self.supported:
      return 0
    now = time.monotonic() if now is None else now
    if now >= self.next_mode:
      self.mode = self.params.get_int('AutoBlinkerControl')
      self.next_mode = now+.2
    if self.mode not in (1, 2):
      return 0  # Preserve the existing lane-change hold when the feature is off.
    if not can_valid:
      return 1
    if now >= self.next_read:
      try:
        with self.path.open() as stream:
          value = json.loads(stream.read(2049))
        self.value = value if isinstance(value, dict) else {}
      except (OSError, ValueError):
        self.value = {}
      self.next_read = now+.05
    return lease_value(self.value, now)  # Recheck age even between reads.
