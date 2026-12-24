"""PV5 cache-only ENGINE_REQ while the comma publishes internal predictions."""
import numpy as np

from jetlink.client import EngineMissing
from jetlink.spec import ModelSpec
from openpilot.common import big_model_catalog as catalog, pv5_live_switch as live
from openpilot.selfdrive.modeld.jetlink.contracts import validate_model_spec
from openpilot.selfdrive.modeld.jetlink.startup import RuntimeHandoff


def paired(peer, item):
  host = live.pins().get(live.host_id())
  return (host is not None and peer.get('carrot_host') == 'jetson'
          and peer.get('carrot_internal_update_v1') is True
          and peer.get('carrot_source_commit') == host[0] == item['source_commit']
          and catalog.last_vehicle_is_pv5())


def resume_spec(peer, default):
  """Use the verified USB host pin, or resume its already resident live graph."""
  if peer.get('carrot_host') != 'jetson' or not live.Path('/TICI').is_file():
    return default
  host = live.host_id()
  if host != catalog.effective_id():
    if not paired(peer, {'source_commit': live.pins()[host][0]}):
      raise ValueError('PV5 USB host does not match the bound profile')
    default = validate_model_spec(ModelSpec.from_dict(catalog.model_spec(host)))
  item = live.request()
  if not item or not paired(peer, item):
    return default
  if item['state'] == 'loading':
    # A fresh HELLO means the previous USB owner never completed validation.
    live.record(live.ENGINE, item, 'failed', 'disconnected')
  if item['state'] not in ('ready', 'active'):
    return default
  if peer.get('loaded') != item['sha256']:
    live.record(live.ENGINE, item, 'failed', 'disconnected')
    return default
  return validate_model_spec(ModelSpec.from_dict(catalog.model_spec(item['target'])))


def switch(client, peer, attached, publish):
  """Called by the sole USB owner, between local IPC sessions, never from modeld."""
  item = live.request()
  if not item or item['state'] != 'requested' or not live.owns_internal(item):
    return None
  if (not paired(peer, item) or client.spec.sha256 != peer.get('loaded')
      or not any(sha == client.spec.sha256 for _, sha in live.pins().values())):
    live.record(live.ENGINE, item, 'failed', 'validation')
    return None

  def stopped():
    current = live.request()
    return (not attached() or not current or current['state'] != 'loading'
            or any(current[k] != item[k] for k in ('token', 'target', 'sha256', 'source_commit')))

  reason = 'validation'
  try:
    expected = validate_model_spec(ModelSpec.from_dict(catalog.model_spec(item['target'])))
    if not live.matches(item, expected) or not live.owns_internal(item) or not attached():
      return None
    if not live.record(live.ENGINE, item, 'loading'):
      return None
    publish('loading', peer=peer, spec=expected)
    if stopped() or not live.owns_internal(item):
      raise ValueError('Internal publication expired before ENGINE_REQ')
    # The exact byte count allows a local ONNX rebuild if the plan aged out.
    # No upload path, installation, bundle swap, or remote download here.
    reason = 'load_failed'
    client.project_output = client.use_n16_exact_map = False
    client.map_sender = None
    result = client.ensure_engine(expected.sha256, expected.nbytes, frame_skip=expected.frame_skip,
                                  build_timeout=900, should_stop=stopped)
    reason = 'validation'
    if not live.matches(item, result) or not live.matches(item, client.spec):
      raise ValueError('Unexpected resident model contract')
    images = np.zeros(expected.warped_shape, np.uint8)
    context = np.zeros(expected.wire_packed_nelem, np.float32)
    for frame in range(10):
      if stopped():
        raise ConnectionError('Jetson session changed during warmup')
      output = client.infer(images, context, frame, reset=True)
      if output.shape != (expected.wire_output_nelem,) or not np.isfinite(output).all():
        raise ValueError('Invalid warmup output')
    state = client.state()
    if state.get('loaded') != expected.sha256 or state.get('engine_state') != 'ready':
      raise ValueError('Engine not ready after warmup')
    if stopped() or not live.record(live.ENGINE, item, 'ready'):
      raise ConnectionError('Switch superseded')
    client.last_state = state
    return result
  except Exception as exc:
    if isinstance(exc, EngineMissing):
      reason = 'not_cached'
    elif isinstance(exc, ConnectionError) or not attached():
      reason = 'disconnected'
    live.record(live.ENGINE, item, 'failed', reason)
    # ensure_engine may already have dropped the old model or changed the
    # transport state. Never offer that client to the next local connection.
    raise RuntimeHandoff('PV5 live engine check failed', stage='live-engine') from exc
  finally:
    client.progress_cb = None
    client._should_stop = lambda: False
