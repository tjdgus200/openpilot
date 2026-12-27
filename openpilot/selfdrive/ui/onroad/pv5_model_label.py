"""Driving model names backed by the existing Jetlink display snapshot."""
from functools import lru_cache

from openpilot.common import big_model_catalog, pv5_live_switch
from openpilot.common.jetlink_status import fresh_value, host_label


_EXTERNAL_NAMES = {
  'n16': 'N16 Nav',
  'flip-flop': 'Flip Flop',
  'ctv3m': 'CTV3M',
  'light-speed': 'Light speed',
  'light-speed-2': 'Light speed v2',
  'fairy-tale-v1-1': 'Fairy Tale v1.1',
  'n16-kr-v8': 'N16 KR v8',
  'springbok': 'Springbock • PV5',
  'springbock': 'Springbock',
  'springbock-noo-v8': 'Springbock PX',
  'impala': 'Impala',
}
_INTERNAL_NAMES = {
  **big_model_catalog.INTERNAL,
  'polaris-vega-2': 'Polaris Vega 2',
  'crumbly-cheddar': 'Crumbly Cheddar',
}


@lru_cache(maxsize=1)
def model_label_identities():
  # These files belong to the running source tree. Neither the pending setting
  # nor the boot selection identifies a live handoff.
  directory = big_model_catalog.DIRECTORY
  catalog = big_model_catalog.read_json(directory / 'catalog.json')
  by_digest = {}
  for key in _EXTERNAL_NAMES:
    if key == 'springbok':
      continue  # Same ONNX digest as stock Springbock.
    entry = catalog.get(key, {})
    if not isinstance(entry, dict):
      continue
    spec = entry.get('jetson_spec')
    if isinstance(spec, str) and entry.get('retired') is not True:
      digest = big_model_catalog.read_json(directory / spec).get('sha256')
      if isinstance(digest, str):
        by_digest[digest] = key

  try:
    pins = pv5_live_switch.pins()
  except (ImportError, OSError, ValueError, TypeError, KeyError, AttributeError):
    pins = {}
  return by_digest, pins, {identity: key for key, identity in pins.items()}


def driving_model_label(snapshot, now: float, *, model_output_fresh: bool, jetson_status: str,
                        usbgpu_active: bool = False) -> str | None:
  if snapshot is None or not model_output_fresh or usbgpu_active:
    return None

  link, model = snapshot
  model = fresh_value(model, now)
  if model.get('active') is False and jetson_status != 'active':
    key = model.get('internal_model')
    return _INTERNAL_NAMES.get(key) if isinstance(key, str) else None
  if model.get('active') is not True or jetson_status != 'active':
    return None

  link = fresh_value(link, now)
  peer = link.get('peer')
  digest = model.get('sha256')
  if (link.get('state') != 'ready' or host_label(peer, link.get('transport', 'usb')) != 'jetSON'
      or not isinstance(digest, str) or digest != link.get('sha256') or peer.get('loaded', digest) != digest):
    return None

  by_digest, pins, by_peer_digest = model_label_identities()
  if 'live_model' in model:
    key = model['live_model']
    pin = pins.get(key) if isinstance(key, str) else None
    return _EXTERNAL_NAMES.get(key) if pin is not None and pin[1] == digest else None

  source = peer.get('carrot_source_commit')
  key = by_peer_digest.get((source, digest)) if isinstance(source, str) else None
  if key is None:
    key = by_digest.get(digest)
  if key == 'springbock-noo-v8' and model.get('model') in (
    'Springbock NOO v8 / Parallax V4.2.14', 'Springbock NOO v8 / Parallax V4.2.25',
  ):
    return 'Springbock NOO'
  return _EXTERNAL_NAMES.get(key)
