"""Allowlisted failure fields retained by the Jetlink connection daemon."""

FAILURE_STAGES = frozenset({'checking_usb', 'checking_files', 'downloading', 'transferring', 'verifying', 'installing'})
HOST_REASONS = ('services_busy', 'probe_failed', 'probe_timeout', 'probe_killed', 'storage', 'authentication',
                'bundle', 'runtime', 'interrupted', 'rollback', 'activation', 'unknown')
FAILURE_REASONS = HOST_REASONS + ('usb_check', 'usb_begin', 'usb_chunk', 'usb_finish', 'usb_incomplete', 'usb_ack',
                                  'usb_timeout', 'usb_link', 'download_hash', 'download_http', 'cache', 'selection',
                                  'host_verify', 'host_install', 'model_hash', 'bundle_hash', 'model_pin',
                                  'release_conflict', 'file_policy', 'unpack', 'model_cache', 'catalog')
PROBE_STEPS = ('import', 'model', 'engine', 'inference', 'output', 'hud', 'runtime', 'unknown')
FAILURE_PACKAGES = ('main', 'lane')


def failure_fields(value):
  """Return only recognized failure codes; never forward raw status/error data."""
  if not isinstance(value, dict):
    return {}
  fields = {}
  for key, allowed in (('failure_stage', FAILURE_STAGES), ('failure_reason', FAILURE_REASONS),
                       ('probe_step', PROBE_STEPS), ('failure_package', FAILURE_PACKAGES)):
    item = value.get(key)
    if isinstance(item, str) and item in allowed:
      fields[key] = item
  exit_code = value.get('probe_exit')
  if type(exit_code) is int and -127 <= exit_code <= 255:
    fields['probe_exit'] = exit_code
  return fields


# Match known messages and filesystem error prefixes from old receivers. Do not interpolate
# a remote exception into the local status file, badge or event log.
_LEGACY = {
  'Selected release verification failed': 'selection',
  'Installed L4T does not match the release': 'runtime',
  'Installed TensorRT/architecture does not match': 'runtime',
  'Bundle source identity mismatch': 'bundle',
  'Bundle model contract differs from manifest': 'model_pin',
  'Existing local release has a different identity': 'release_conflict',
  'Local experiment asset is missing or corrupt: host.tar.gz': 'bundle_hash',
  'Local experiment asset is missing or corrupt: model.onnx': 'model_hash',
  'Transfer the verified USB package before selecting it': 'usb_incomplete',
  'Invalid local model cache symlink': 'model_cache',
  'Invalid local experiment record': 'catalog',
  'Local experiment is not registered for this selection': 'catalog',
  'Local experiment must be a root-owned, non-writable regular file/directory': 'file_policy',
  'Unsafe host bundle member': 'unpack',
  'Unsafe host bundle link': 'unpack',
  'Activation requires stopped inference and HUD services; use the next boot': 'services_busy',
  'Selected release does not support protected storage; keeping current runtime': 'storage',
  'Jetson update operation interrupted': 'interrupted',
  'Candidate validation failed; previous release retained': 'rollback',
}


def host_failure(value):
  """Separate release selection/staging on Jetson from comma's USB FINISH."""
  fields = failure_fields(value)
  fields.pop('failure_package', None)  # A host status cannot identify a sender operation.
  error = value.get('error')
  legacy = _LEGACY.get(error) if isinstance(error, str) else None
  if isinstance(error, str) and error.startswith(('[Errno 28] No space left on device', '[Errno 30] Read-only file system')):
    legacy = 'storage'
  if fields.get('failure_reason') not in HOST_REASONS or fields.get('failure_reason') == 'unknown':
    phase = fields.get('failure_stage')
    reason = legacy or {'verifying': 'host_verify', 'installing': 'host_install'}.get(phase)
    if reason:
      fields['failure_reason'] = reason
    elif fields.get('failure_reason') != 'unknown':
      fields.pop('failure_reason', None)
  if legacy == 'selection':
    fields.setdefault('failure_stage', 'verifying')
  return {'state': 'failed', **fields}
