"""Separate Carrot v2 capabilities for two pinned graph-stateful N16 exports.

This changes only the response prefix. The engine must still validate its full
output and commit all recurrent feedback before projecting a successful reply.
"""
import hashlib
import json

CAPABILITY = 'carrot_n16_driving_output_v1'
IPC_CAPABILITY = 'carrot_n16_driving_output_ipc_v1'
FLAG = 1 << 5
IPC_FLAG = 1 << 1  # bit zero of the local request remains RESET_QUEUES
COUNT = 2066
FULL_COUNT = 18580
OMITTED = frozenset(('hidden_state', 'map_features', 'navigation_features', 'pad'))
MODEL_SHA256 = '01effc679eb46d6036ce0302673a87fe2dcfcc95a679daeeb929679e53c3647a'
SPEC_SHA256 = '63b2097c114bade03c5ec7ded978d73032a93bb525c03f9b78eddf49809f8b71'
KR_CAPABILITY = 'carrot_n16_kr_v8_driving_output_v1'
KR_MODEL_SHA256 = '82c9330e32bee3909aff9bd34461c51c2b2b4f5434ec06721b2b3b6332a4392e'
KR_SPEC_SHA256 = '3be7977c36fc4071b7cc8fe8c091cd83935582d43fd6284d64fd92e9ed4abf4f'


def canonical(value):
  return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)


def descriptor(*, kr=False):
  return {'schema': 1, 'model_sha256': KR_MODEL_SHA256 if kr else MODEL_SHA256,
          'spec_sha256': KR_SPEC_SHA256 if kr else SPEC_SHA256,
          'dtype': 'float32-le', 'start': 0, 'count': COUNT, 'full_count': FULL_COUNT}


def matches(value, *, kr=False):
  # JSON equality alone accepts True == 1 and 2066.0 == 2066.
  try:
    return type(value) is dict and canonical(value) == canonical(descriptor(kr=kr))
  except (TypeError, ValueError):
    return False


def eligible(spec):
  return (spec is not None and spec.stateful and spec.sha256 == MODEL_SHA256 and
          hashlib.sha256(canonical(spec.to_dict()).encode()).hexdigest() == SPEC_SHA256)


def kr_eligible(spec):
  return (spec is not None and spec.stateful and spec.sha256 == KR_MODEL_SHA256 and
          hashlib.sha256(canonical(spec.to_dict()).encode()).hexdigest() == KR_SPEC_SHA256)


def staging_eligible(spec):
  return eligible(spec) or kr_eligible(spec)


def negotiated(spec, n16, kr):
  return (n16 and eligible(spec)) or (kr and kr_eligible(spec))
