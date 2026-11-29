"""Immutable data source for the optional PV5 lane-color observer."""
from pathlib import Path

PROFILE = 'pv5-observer-unet-6589526a'
UPSTREAM_COMMIT = '829784d69e9acf4fbbe2d3d9cbd31bc2d3b344df'
MODEL_NAME = 'UnetLane_mutilLane_ZQ.onnx'
MODEL_SHA = '6589526a721b012bf5135ed2e2632ca03266ebd2494fe3b0a14f2c01f6d799db'
MODEL_BYTES = 11_363_117
MODEL_URL = (f'https://raw.githubusercontent.com/cqu20160901/UNetMultiLane_onnx_tensorRT_rknn_horizon/'
             f'{UPSTREAM_COMMIT}/onnx/{MODEL_NAME}')
DESCRIPTOR = Path(__file__).with_name('pv5_color_descriptor.tgz')
DESCRIPTOR_SHA = 'f8d947caf064c4cb274eee0b2bd019298b5d1578966126ac1154d1417074e8f5'
DESCRIPTOR_BYTES = 259


def source_manifest(release):
  profile = release.get('profile', '')
  if release.get('delivery') != 'usb' or not isinstance(profile, str) or not profile.startswith('jetson-pv5-'):
    return None
  if not profile.startswith('jetson-pv5-color-'):
    # Feature names in release tags change with each HUD update. Current
    # model-paired packages all ship the observer; resolve the actual pins.
    from openpilot.common import big_model_catalog as catalog
    if not any(catalog.usb_release(key) == release for key, entry in catalog.catalog().items()
               if not entry.get('retired')):
      return None
  return {'format': 2, 'delivery': 'usb', 'integrity': 'sha256', 'profile': PROFILE, 'source_commit': UPSTREAM_COMMIT,
          'runtime': release['runtime'], 'storage_format': 1,
          'bundle': {'size': DESCRIPTOR_BYTES, 'sha256': DESCRIPTOR_SHA,
                     'url': f'https://raw.githubusercontent.com/tjdgus200/openpilot/{release["source_commit"]}/tools/jetlink/{DESCRIPTOR.name}'},
          'model': {'size': MODEL_BYTES, 'sha256': MODEL_SHA, 'url': MODEL_URL}}


def register(client, release, cache, allowed, progress, **options):
  """Register the original source before the driving release's stopped-service probe."""
  import hashlib
  from tools.jetlink import usb_release_client as sender  # noqa: TID251
  source = source_manifest(release)
  if source is None:
    return

  class SourceUnavailable(Exception):
    pass

  def prepare(item, cache, allowed, progress):
    try:
      if item == source['bundle']:
        sender.require_permission(allowed)
        data = DESCRIPTOR.read_bytes()
        if len(data) != DESCRIPTOR_BYTES or hashlib.sha256(data).hexdigest() != DESCRIPTOR_SHA:
          raise ValueError('Invalid PV5 color observer descriptor')
        return DESCRIPTOR
      return sender.asset(item, cache, allowed, progress)
    except sender.PermissionLost:
      raise
    except (ValueError, OSError) as exc:
      raise SourceUnavailable from exc

  try:
    # BEGIN (also on older receivers) short-circuits before preparing any asset
    # if Jetson already registered this exact immutable pair. Never select it.
    sender.upload(client, source, cache, allowed, progress, prepare_asset=prepare, **options)
  except (SourceUnavailable, sender.RegistrationRejected):
    # Recheck before returning to the main update. USB transport errors and
    # explicit PermissionLost escape normally. An optional source cannot veto
    # the independently verified driving package.
    sender.require_permission(allowed)
    return False
  return True
