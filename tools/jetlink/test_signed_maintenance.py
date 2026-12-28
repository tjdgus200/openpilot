"""Prove that native-model maintenance names the exact frozen boot release."""
import base64
from itertools import count
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

import boot_update as boot
from jetlink import protocol
import update_host as update
from openpilot.common import big_model_catalog as catalog, jetlink_maintenance as maintenance, jetson_model
from openpilot.common import pv5_live_switch
from openpilot.selfdrive.modeld.jetlink import startup


BOOT_ID = '75c8282f-c5cb-4d07-80a7-538c91901518'
RELEASE = catalog.USB_PIN.with_name('host_release.json')


@pytest.fixture
def frozen_boot(tmp_path, monkeypatch):
  marker = tmp_path / 'TICI'
  marker.touch()

  def platform_path(*parts):
    return marker if parts == ('/TICI',) else Path(*parts)

  for module in (catalog, jetson_model):
    monkeypatch.setattr(module, 'Path', platform_path)
  monkeypatch.setattr(catalog, 'storage', lambda: tmp_path / 'models')
  monkeypatch.setattr(catalog, 'boot_id', lambda: BOOT_ID)
  monkeypatch.setattr(catalog, 'last_vehicle_is_pv5', lambda: True)
  monkeypatch.setattr(maintenance, 'REQUEST', tmp_path / 'request.json')
  monkeypatch.setattr(maintenance, 'ACK', tmp_path / 'ack.json')
  monkeypatch.setattr(update, 'ROOT', tmp_path)
  monkeypatch.setattr(update, 'PROTECTED_MARKER', tmp_path / 'no-protection')

  def freeze(key, *, parallax=False, study=False, lab=False):
    monkeypatch.setattr(catalog, 'parallax_requested', lambda: parallax)
    monkeypatch.setattr(catalog, 'study_requested', lambda: study)
    monkeypatch.setattr(catalog, 'lab_consent', lambda: lab)
    catalog.atomic_json(catalog.storage() / 'selection.json', {'selected': key})
    catalog.select_internal('scarab')
    assert catalog.freeze_boot() == key
    assert catalog.internal_id() == 'scarab'

  return freeze


def completed_proof():
  owner = maintenance.Owner(clock=lambda: 100.)
  lease = maintenance.Lease(clock=lambda: 100.)
  assert not lease.allowed()
  assert owner.held(external=False)
  owner.completed()
  return maintenance.read(maintenance.ACK), lease


def receive(manifest, proof):
  gate = boot.Gate()
  session = boot.BootstrapSession(None, gate)
  payload = json.dumps({'manifest': manifest, 'internal': proof}).encode()
  session.handle(SimpleNamespace(seq=1, msg_type=boot.MESSAGE, payload=payload))
  return gate


def send_boot_selection(lease, monkeypatch):
  monkeypatch.setattr(maintenance, '_lease', lease)
  monkeypatch.setitem(sys.modules, 'openpilot.common.params',
                      SimpleNamespace(Params=lambda: SimpleNamespace(get_bool=lambda key: key == 'IsOnroad')))
  gate = boot.Gate()
  selections, replies, reports = [], [], []
  seq = count(1)
  session = boot.BootstrapSession(SimpleNamespace(send_json=lambda kind, _, value: replies.append((kind, value))), gate)

  def send(kind, seq, value):
    if kind == startup.MESSAGE:
      selections.append(value)
    session.handle(SimpleNamespace(seq=seq, msg_type=kind, payload=json.dumps(value).encode()))

  def state():
    send(protocol.Msg.STATE_REQ, next(seq), {})
    kind, value = replies.pop()
    assert kind == protocol.Msg.STATE_RESP
    return value

  def publish(event, *, peer, host_update):
    assert event == 'updating'
    reports.append(host_update)

  client = SimpleNamespace(t=SimpleNamespace(send_json=send), state=state, _next_seq=lambda: next(seq))
  peer = {'carrot_host': 'jetson', startup.CAPABILITY: True, maintenance.CAPABILITY: True,
          'engine_state': 'none', 'loaded': None}
  # Disconnect after one real SELECT and STATE response without ticking activation.
  with pytest.raises(ConnectionError, match='Jetson disconnected during boot release check'):
    startup.wait_for_boot_update(client, peer, None, lambda: not reports, publish, sleep=lambda _: None)
  assert len(selections) == len(reports) == 1
  return gate, selections[0]


@pytest.mark.parametrize(('key', 'filename', 'flags'), [
  ('springbock', 'springbock-release.json', {}),
  ('springbock', 'parallax-release.json', {'parallax': True}),
  ('springbock-noo-v8', 'noo-release.json', {}),
  ('springbock-noo-v8', 'noo-study-release.json', {'study': True}),
  ('springbock-noo-v8', 'noo-lab-release.json', {'study': True, 'lab': True}),
])
def test_frozen_signed_selection_proves_ownership_to_bootstrap(frozen_boot, monkeypatch, key, filename, flags):
  frozen_boot(key, **flags)
  manifest = catalog.read_json(catalog.DIRECTORY / filename)
  assert jetson_model.selected_release(RELEASE, required=True) == manifest
  # A preference change after boot does not change native ownership identity.
  catalog.atomic_json(catalog.storage() / 'selection.json', {'selected': 'impala'})
  assert catalog.preferences()['selected'] == 'impala'
  assert catalog.effective_id() == key

  proof, lease = completed_proof()
  gate, sent = send_boot_selection(lease, monkeypatch)
  assert gate.selected == manifest, gate.telemetry()['error']
  assert sent == {'manifest': manifest, 'internal': proof}
  assert proof['boot'] == BOOT_ID
  assert proof['release'] == manifest['source_commit']
  assert boot.internal_proof(proof)
  assert lease.allowed() and lease.proof == proof

  assert gate.source_commit == manifest['source_commit']
  assert gate.allowed() and not gate.waiting_comma()


@pytest.mark.parametrize('key', pv5_live_switch.MODELS)
def test_paired_usb_release_keeps_its_exact_ownership_identity(frozen_boot, key):
  frozen_boot(key)
  manifest = catalog.usb_release(key)
  assert manifest is not None
  assert jetson_model.selected_release(RELEASE, required=True) == manifest

  proof, _ = completed_proof()
  assert proof['release'] == manifest['source_commit']
  assert boot.internal_proof(proof)


@pytest.mark.parametrize('invalid', ['missing', 'model_mismatch', 'source_commit', 'missing_signature'])
def test_bad_signed_manifest_cannot_prove_native_ownership(frozen_boot, tmp_path, monkeypatch, invalid):
  frozen_boot('springbock')
  entry = catalog.selected()
  manifest = catalog.read_json(catalog.DIRECTORY / entry['jetson_release'])
  path = tmp_path / 'invalid-release.json'
  if invalid == 'model_mismatch':
    manifest['model']['sha256'] = '0' * 64
  elif invalid == 'source_commit':
    manifest['source_commit'] = 'not-a-commit'
  elif invalid == 'missing_signature':
    del manifest['signature']
  if invalid != 'missing':
    path.write_text(json.dumps(manifest), encoding='utf-8')
  monkeypatch.setattr(catalog, 'selected', lambda: {**entry, 'jetson_release': str(path)})

  proof, _ = completed_proof()
  assert not boot.internal_proof(proof)
  valid = catalog.read_json(catalog.DIRECTORY / entry['jetson_release'])
  gate = receive(valid, proof)
  assert gate.selected is None and not gate.allowed()
  assert gate.telemetry()['error'] == 'Selected release verification failed'


def test_bootstrap_rejects_corrupted_signature_with_well_formed_proof(frozen_boot):
  frozen_boot('springbock')
  manifest = catalog.read_json(catalog.DIRECTORY / 'springbock-release.json')
  signature = bytearray(base64.b64decode(manifest['signature']))
  signature[0] ^= 1
  manifest['signature'] = base64.b64encode(signature).decode('ascii')
  proof = {'boot': BOOT_ID, 'release': manifest['source_commit'], 'token': 'a' * 32, 'internal': True}

  assert boot.internal_proof(proof)
  gate = receive(manifest, proof)
  assert gate.selected is None and not gate.allowed()
  assert gate.telemetry()['error'] == 'Selected release verification failed'


def test_local_experiment_cannot_borrow_springbock_ownership(frozen_boot, tmp_path, monkeypatch):
  frozen_boot('springbock')
  manifest = catalog.read_json(catalog.DIRECTORY / 'springbock-release.json')
  local = {'format': 1, 'delivery': 'local', 'profile': 'springbock-experiment',
           'model': {field: manifest['model'][field] for field in ('sha256', 'size')}}
  catalog.atomic_json(tmp_path / 'local_host_release.json', local)
  platform_path = jetson_model.Path
  monkeypatch.setattr(jetson_model, 'Path',
                      lambda *parts: tmp_path / RELEASE.name if Path(*parts) == RELEASE else platform_path(*parts))
  assert jetson_model.selected_release(RELEASE, required=True) == local

  proof, _ = completed_proof()
  assert not boot.internal_proof(proof)
  gate = receive(manifest, proof)
  assert gate.selected is None and not gate.allowed()
  assert gate.telemetry()['error'] == 'Selected release verification failed'
