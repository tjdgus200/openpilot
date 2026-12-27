import json
import sys
from types import SimpleNamespace
import threading

import pytest

from openpilot.common import big_model_catalog as C
from openpilot.selfdrive.modeld import model_library as library
from tools.jetlink import model_library as wire  # noqa: TID251 -- standalone host protocol


@pytest.fixture(autouse=True)
def official_or_pv5_package(monkeypatch, tmp_path):
  # Official two-model behavior has no PV5 USB pin. Paired-package cases below
  # supply one explicitly; all original official selection assertions remain.
  monkeypatch.setattr(C, 'USB_PIN', tmp_path / 'usb-pv5.json')
  monkeypatch.setattr(C, 'USB_DIRECTORY', tmp_path)


def pv5_manifest(key='n16'):
  path = C.ROOT / 'openpilot/selfdrive/modeld/jetlink/usb_host_sha256_release.json'
  value = json.loads(path.read_text())
  spec = C.model_spec(key)
  value['model'].update(sha256=spec['sha256'], size=spec['nbytes'])
  value['profile'] = 'test-' + key
  value['source_commit'] = {'n16': 'a', 'flip-flop': 'b', 'ctv3m': 'c', 'light-speed': 'd', 'light-speed-2': 'e',
                            'fairy-tale-v1-1': 'f', 'springbok': '7', 'impala': '8'}[key] * 40
  return value


def test_pv5_usb_package_exposes_only_matching_models(store):
  C.USB_PIN.write_text(json.dumps(pv5_manifest()))
  assert set(C.available()) == {'n16', 'springbock', 'springbock-noo-v8'}
  assert C.freeze_boot() == 'n16'
  with pytest.raises(ValueError, match='not available'):
    C.select('flip-flop')
  assert C.preferences()['selected'] == 'n16'


@pytest.mark.parametrize('value', [{}, {'model': {}}, {'model': {'sha256': 'wrong', 'size': 1}}])
def test_unknown_pv5_package_never_guesses_a_model(value):
  C.USB_PIN.write_text(json.dumps(value))
  with pytest.raises(ValueError, match='USB'):
    C.available()


@pytest.mark.parametrize('model', [None, [], 'n16'])
def test_malformed_pv5_package_model_fails_closed(model):
  value = pv5_manifest()
  value['model'] = model
  C.USB_PIN.write_text(json.dumps(value))
  with pytest.raises(ValueError, match='USB'):
    C.available()


def test_per_model_pv5_packages_preserve_reboot_selection(store, monkeypatch):
  C.USB_PIN.write_text(json.dumps(pv5_manifest()))
  for key in ('n16', 'flip-flop'):
    (C.USB_DIRECTORY / ('pv5-usb-' + key + '.json')).write_text(json.dumps(pv5_manifest(key)))
  assert set(C.available()) == {'n16', 'flip-flop', 'springbock', 'springbock-noo-v8'}
  assert C.freeze_boot() == 'n16'
  C.select('flip-flop')
  assert C.effective_id() == C.freeze_boot() == 'n16'
  assert C.usb_release(C.effective_id())['profile'] == 'test-n16'
  monkeypatch.setattr(C, 'boot_id', lambda: 'boot-two')
  assert C.freeze_boot() == 'flip-flop'
  assert C.usb_release(C.effective_id())['model']['sha256'] == C.model_spec('flip-flop')['sha256']
  C.select('n16')
  assert C.effective_id() == 'flip-flop'


@pytest.mark.parametrize('fault', ['model', 'commit', 'invalid'])
def test_bad_per_model_package_is_never_offered(store, fault):
  C.USB_PIN.write_text(json.dumps(pv5_manifest()))
  value = pv5_manifest('flip-flop')
  if fault == 'model':
    value['model']['sha256'] = 'c' * 64
  elif fault == 'commit':
    value['source_commit'] = pv5_manifest()['source_commit']
  else:
    value['integrity'] = 'none'
  (C.USB_DIRECTORY / 'pv5-usb-flip-flop.json').write_text(json.dumps(value))
  with pytest.raises(ValueError, match='USB|source commits'):
    C.available()


def test_model_choice_does_not_use_retired_or_arbitrary_paths(store):
  C.USB_PIN.write_text(json.dumps(pv5_manifest()))
  for key in ('md-v3', '../n16', 'unknown'):
    with pytest.raises(ValueError, match='unknown or retired'):
      C.usb_release(key)


@pytest.mark.parametrize('key', ['ctv3m', 'light-speed', 'light-speed-2', 'fairy-tale-v1-1', 'springbok', 'impala'])
def test_pv5_model_requires_pv5_package_and_stays_frozen_until_reboot(store, monkeypatch, key):
  assert key not in C.available()  # Require our matching PV5 package, not an official host.
  with pytest.raises(ValueError, match='not available'):
    C.select(key)
  C.USB_PIN.write_text(json.dumps(pv5_manifest()))
  for model in ('n16', 'flip-flop', 'ctv3m', 'light-speed', 'light-speed-2', 'fairy-tale-v1-1', 'springbok', 'impala'):
    (C.USB_DIRECTORY / ('pv5-usb-' + model + '.json')).write_text(json.dumps(pv5_manifest(model)))
  assert set(C.available()) == {'n16', 'flip-flop', 'ctv3m', 'light-speed', 'light-speed-2', 'fairy-tale-v1-1', 'springbok', 'impala', 'springbock', 'springbock-noo-v8'}
  assert C.freeze_boot() == 'n16'
  C.select(key)
  assert C.freeze_boot() == C.effective_id() == 'n16'
  monkeypatch.setattr(C, 'boot_id', lambda: 'ctv3m-boot')
  assert C.freeze_boot() == key
  assert C.usb_release(C.effective_id())['source_commit'] == pv5_manifest(key)['source_commit']
  assert not C.noo(key)
  C.select('flip-flop')
  assert C.effective_id() == key


@pytest.mark.parametrize('key', ['ctv3m', 'light-speed', 'light-speed-2', 'fairy-tale-v1-1', 'springbok', 'impala'])
@pytest.mark.parametrize('fault', ['model', 'source'])
def test_pv5_model_rejects_other_models_package_and_duplicate_runtime_id(store, fault, key):
  C.USB_PIN.write_text(json.dumps(pv5_manifest()))
  value = pv5_manifest(key)
  if fault == 'model':
    value['model'] = pv5_manifest('flip-flop')['model']
  else:
    value['source_commit'] = pv5_manifest('n16')['source_commit']
  (C.USB_DIRECTORY / ('pv5-usb-' + key + '.json')).write_text(json.dumps(value))
  with pytest.raises(ValueError, match='model|source commits'):
    C.available()


@pytest.fixture
def store(monkeypatch, tmp_path):
  monkeypatch.setenv('CARROT_BIG_MODEL_DIR', str(tmp_path))
  monkeypatch.setattr(C, 'boot_id', lambda: 'boot-one')
  library._SIZES.clear()
  return tmp_path


def test_selection_waits_for_real_reboot_and_recovers_corrupt_settings(store, monkeypatch):
  assert C.freeze_boot() == 'n16'
  C.select('flip-flop')
  assert C.preferences()['selected'] == 'flip-flop'
  assert C.freeze_boot() == C.effective_id() == 'n16'
  monkeypatch.setattr(C, 'boot_id', lambda: 'boot-two')
  assert C.freeze_boot() == C.effective_id() == 'flip-flop'
  (store / 'selection.json').write_text('{invalid')
  assert C.preferences()['selected'] == 'n16'
  assert C.effective_id() == 'flip-flop'


@pytest.mark.parametrize('key', ['../n16', '', 'unknown', 'https://example/model'])
def test_only_reviewed_models_selectable(store, key):
  with pytest.raises(ValueError):
    C.select(key)
  assert not (store / 'selection.json').exists()


def test_springbok_is_pv5_jetson_only_and_uses_its_own_spec():
  entry = C.catalog()['springbok']
  assert entry['display_name'] == 'Springbok (96459b27)'
  assert entry['source_ref'] == 'commaai/openpilot@v1.0'
  assert entry['jetson_spec'] == 'springbok.json'
  assert C.model_spec('springbok')['sha256'] == '833d8f965c5db6dcfdf4ef6a5ac29e1470283b3e10bb6c0fd9094c3cca5b6432'
  assert entry['requires_pv5_usb'] is True and entry['pv5_only'] is True
  assert 'egpu' not in entry and 'jetson_release' not in entry


def test_impala_is_pv5_jetson_only_and_uses_its_own_spec():
  entry = C.catalog()['impala']
  assert entry['name'] == 'Impala'
  assert entry['display_name'] == 'Impala (0468a55e)'
  assert entry['source_ref'] == 'commaai/openpilot@d26b88a9f5e5634db05c3dc289284d67132e2e0a'
  assert entry['jetson_spec'] == 'impala.json'
  spec = C.model_spec('impala')
  assert spec['sha256'] == '1c0b59d6b9e5a499cf491bdd7020303f30bd2b022a5fba68ca57d42f4cb2627d'
  assert spec['nbytes'] == 764143646
  assert spec['checkpoint'].endswith('/0468a55e-bf03-45c9-a32e-e5d05f42b412/24576')
  reference = C.model_spec('springbok')
  assert all(spec[field] == reference[field] for field in ('input_shapes', 'output_shapes', 'output_slices', 'frame_skip'))
  assert spec['sha256'] != reference['sha256']
  assert entry['requires_pv5_usb'] is True and entry['pv5_only'] is True
  assert 'egpu' not in entry and 'jetson_release' not in entry


@pytest.mark.parametrize('key', ['ctv3m', 'fairy-tale-v1-1'])
def test_egpu_manifests_survive_branch_retirement(key):
  entry = C.catalog()[key]
  assert entry['manifest_url'] == ('https://raw.githubusercontent.com/tjdgus200/openpilot/'
                                   '456de6a7c4bce3aec8040fc7d9ee2f3b6187c403/'
                                   f'openpilot/selfdrive/modeld/model_catalog/{key}-egpu.json')
  assert json.loads((C.DIRECTORY / f'{key}-egpu.json').read_text()) == entry['egpu']


def test_official_inputs_and_retired_legacy_alias():
  assert set(C.available()) == {'n16', 'flip-flop', 'springbock', 'springbock-noo-v8'}
  assert C.catalog()['md-v3']['retired']
  assert C.noo('n16')
  assert {key for key in C.catalog() if C.noo(key)} == {'n16', 'n16-kr-v8', 'springbock-noo-v8'}
  assert C.model_spec('md-v3') == C.model_spec('flip-flop')
  assert C.catalog()['md-v3']['egpu']['sha256'] != C.catalog()['flip-flop']['egpu']['sha256']
  sys.path.insert(0, str(C.ROOT / 'third_party/jetlink'))
  from jetlink.spec import ModelSpec
  from openpilot.selfdrive.modeld.jetlink.contracts import validate_model_spec, model_name

  for key in C.catalog():
    spec = ModelSpec.from_dict(C.model_spec(key))
    assert validate_model_spec(spec) is spec
    # Same tensor metadata, distinct launch and package identities. A bare spec
    # can only produce the canonical upstream label.
    if key == 'springbok':
      assert C.model_spec(key) == C.model_spec('springbock')
      assert C.catalog()[key]['jetson_spec'] != C.catalog()['springbock']['jetson_spec']
    label = {'md-v3': 'flip-flop', 'springbok': 'springbock'}.get(key, key)
    if key == 'springbock-noo-v8':
      from jetlink import parallax_wire as px
      assert model_name(spec) == ('Springbock NOO v8 / Parallax V4.2.25' if px.V8 else 'Springbock + Parallax V4.2.25')
    else:
      assert model_name(spec) == C.catalog()[label]['display_name']
  from openpilot.selfdrive.modeld.generic_model_runtime import model_metadata

  for key, fixture in [('md-v3', 'md_v3_metadata.json'), ('flip-flop', 'flip_flop_metadata.json'), ('light-speed', 'light_speed_metadata.json'), ('light-speed-2', 'light_speed_2_metadata.json')]:
    raw = json.loads((C.ROOT / 'openpilot/selfdrive/modeld/tests/fixtures' / fixture).read_text())
    checkpoint, slices, states, count = model_metadata(raw)
    expected = C.model_spec(key)
    assert checkpoint == expected['checkpoint']
    assert {k: [v.start, v.stop] for k, v in slices.items()} == expected['output_slices']
    assert count == expected['output_shapes']['outputs'][1]
    assert 'nav_map' not in raw['input_specs']


def test_delete_protects_boot_pending_and_active_but_removes_unused(store):
  C.freeze_boot()
  C.select('flip-flop')
  for key in ('n16', 'flip-flop'):
    with pytest.raises(ValueError):
      library._remove_cache(key)
  files = library.paths('md-v3')
  for path in files[:2]:
    path.write_bytes(b'model')
  files[2].mkdir(parents=True)
  (files[2] / 'model.pkl').write_bytes(b'copy')
  other = store / 'keep'
  other.write_text('keep')
  library._remove_cache('md-v3')
  assert not any(path.exists() for path in files)
  assert other.read_text() == 'keep'
  assert 'hidden' not in C.preferences()
  assert C.read_json(store / 'jetson-delete.json')['models'] == ['md-v3']
  assert 'md-v3' not in C.available()
  C.atomic_json(store / 'state.json', {'active': C.catalog()['md-v3']['egpu']})
  with pytest.raises(ValueError):
    library._remove_cache('md-v3')


def test_cache_inventory_counts_hardlink_once(store):
  import os

  first = store / 'first'
  first.write_bytes(b'123456')
  try:
    os.link(first, store / 'second')
  except OSError:
    pytest.skip('hardlinks unsupported')
  assert library.unique_bytes([store]) == 6


def test_host_deletes_only_unused_identity_and_rejects_inflight(store):
  sys.path.insert(0, str(C.ROOT / 'third_party/jetlink'))
  from jetlink.server.cache import EngineCache

  cache = EngineCache(store, SimpleNamespace(tag=lambda: 'test', suffix='.plan'))
  n16, md = C.model_spec('n16')['sha256'], C.model_spec('md-v3')['sha256']
  for sha in (n16, md):
    for path in (cache.model_path(sha), cache.entry(sha).path, cache.entry(sha).meta_path):
      path.write_bytes(b'123')
  host = SimpleNamespace(lock=threading.Lock(), cache=cache, job=None, loaded=SimpleNamespace(sha256=n16))
  result = wire.host_request(host, {'delete': [n16, md]}, C.ROOT)
  assert result['deleted'] == [md] and result['models'][n16] == 9 and result['models'][md] == 0
  with pytest.raises(ValueError):
    wire.host_request(host, {'delete': ['../unknown']}, C.ROOT)
  host.job = SimpleNamespace(state='building')
  with pytest.raises(ValueError):
    wire.host_request(host, {'delete': []}, C.ROOT)
  host.job.state = 'ready'
  assert wire.host_request(host, {'delete': []}, C.ROOT)['models'][n16] == 9


def test_client_does_no_io_onroad_or_with_old_peer(store, monkeypatch):
  monkeypatch.setattr(wire.time, 'monotonic', lambda: 100)
  params = SimpleNamespace(get_bool=lambda key: key == 'IsOnroad')
  client = object()  # Any attempted I/O would fail.
  wire.Client({wire.CAPABILITY: True}).idle(client, params)
  wire.Client({}).idle(client, SimpleNamespace(get_bool=lambda key: key == 'IsOffroad'))
  assert not (store / 'jetson-library.json').exists()


def test_jetson_inventory_is_not_presented_as_live_after_reboot(store):
  C.atomic_json(store / 'jetson-library.json', {'boot': 'old', 'updated': 100, 'models': {}})
  result = library.status()
  assert not result['jetson_inventory_fresh']
  assert all(row['jetson_bytes'] is None for row in result['models'])


@pytest.mark.parametrize('value', [{'selected': [], 'hidden': [{}]}, {'selected': None}, {'selected': 'gone'}])
def test_bad_preferences_never_select_unreviewed_model(store, value):
  C.atomic_json(store / 'selection.json', value)
  C.atomic_json(store / 'boot-selection.json', dict(value, boot=C.boot_id()))
  assert C.preferences()['selected'] == 'n16'
  assert C.freeze_boot() == C.effective_id() == 'n16'


def test_alias_delete_keeps_shared_selected_jetson_model(store):
  C.freeze_boot()
  C.select('flip-flop')
  library._remove_cache('md-v3')
  sent = []
  client = SimpleNamespace(
    _next_seq=lambda: 1,
    t=SimpleNamespace(send_json=lambda *args: sent.append(args)),
    _expect=lambda *args: SimpleNamespace(payload=json.dumps({'models': {}, 'deleted': []}).encode()),
  )
  wire.Client({wire.CAPABILITY: True})._exchange(client)
  assert sent[0][2] == {'delete': []}
  assert C.read_json(store / 'jetson-delete.json')['models'] == []


def test_catalog_releases_are_signed_and_match_exact_onnx_contracts():
  from update_host import validate_manifest, verify_signature
  for key, entry in C.catalog().items():
    if entry.get('requires_pv5_usb'):
      assert key in ('ctv3m', 'light-speed', 'light-speed-2', 'fairy-tale-v1-1', 'n16-kr-v8', 'springbok', 'impala') and 'jetson_release' not in entry
      continue  # USB owner policy is separate; never fabricate an official signature.
    release = json.loads((C.DIRECTORY / entry['jetson_release']).read_text())
    validate_manifest(release)
    verify_signature(release)
    assert release['model']['sha256'] == C.model_spec(key)['sha256']
    assert release['model']['size'] == C.model_spec(key)['nbytes']


def test_ctv3m_pin_and_existing_queue_contract():
  import numpy as np
  from jetlink.spec import ModelSpec
  from jetlink.queues import StatefulQueues
  from jetlink.output_projection import eligible
  from openpilot.selfdrive.modeld.jetlink.contracts import validate_model_spec, parse_outputs, model_name
  from openpilot.selfdrive.modeld.parse_model_outputs import Parser

  spec = ModelSpec.from_dict(C.model_spec('ctv3m'))
  validate_model_spec(spec)
  assert spec.sha256 == '404a18cfd86d29637d20c697dfde245bb47c666ae016730ab674c65f4d1e1aa4'
  assert spec.nbytes == 766354845 and not eligible(spec)
  assert model_name(spec) == 'CTV3M (bf3e3631b3)'
  assert 'f78ed37d-afad-4dbc-8050-40ea885eedde/12864' in spec.checkpoint
  reference = C.model_spec('flip-flop')
  for key in ('input_shapes', 'output_shapes', 'output_slices', 'frame_skip'):
    assert spec.to_dict()[key] == reference[key]
  assert parse_outputs(Parser(), spec, np.zeros(spec.output_nelem, np.float32))['plan'].shape == (1, 33, 15)
  dest = {key: np.zeros(shape, np.float16 if key in ('new_img', 'state_img_q') else np.float32)
          for key, shape in spec.input_shapes.items()}
  queues = StatefulQueues(spec, dest)
  image = np.arange(np.prod(spec.warped_shape), dtype=np.uint8).reshape(spec.warped_shape)
  queues.step_into(image, np.zeros(spec.packed_nelem, np.float32), dest)
  assert np.array_equal(dest['new_img'], image.astype(np.float16))
  outputs = {key: np.ones(shape, dest[key.removeprefix('next_')].dtype if key.startswith('next_') else np.float32)
             for key, shape in spec.output_shapes.items()}
  queues.feedback(outputs)
  assert all(np.all(state == 1) for state in queues.state.values())
  queues.reset()
  assert all(not np.any(state) for state in queues.state.values())
  outputs['outputs'][0, 0] = np.nan
  with pytest.raises(FloatingPointError):
    queues.feedback(outputs)


def test_ctv3m_precompiled_identity_is_pinned_without_network(monkeypatch):
  from openpilot.selfdrive.modeld import big_model
  entry = C.catalog()['ctv3m']
  monkeypatch.setattr(big_model, 'urlopen', lambda *a, **kw: pytest.fail('catalog pin fetched network'))
  value = big_model.fetch_manifest(entry['manifest_url'])
  assert json.loads((C.DIRECTORY / 'ctv3m-egpu.json').read_text()) == entry['egpu']
  assert value.sha256 == '4937fc6f04367b28328fe3bc0d1463a245725d039ddaab29406cc565fd5c8ed4'
  assert value.size == 773082315
  assert value.url.startswith('https://huggingface.co/buckets/commaai/openpilot-lfs/resolve/sha256/')


def test_light_speed_contract_and_parser_use_matching_metadata():
  import numpy as np
  from jetlink.spec import ModelSpec
  from jetlink.output_projection import eligible
  from openpilot.selfdrive.modeld.jetlink.contracts import validate_model_spec, parse_outputs
  from openpilot.selfdrive.modeld.parse_model_outputs import Parser

  spec = ModelSpec.from_dict(C.model_spec('light-speed'))
  assert validate_model_spec(spec) is spec
  assert spec.sha256 == '6274eb4a3f3eb7ad1ab341d222bbba2ba709b06645dbbd15ac4971d6cb22ab21'
  assert spec.nbytes == 792305602 and not eligible(spec)
  assert spec.checkpoint.endswith('f22b8b34-0983-4185-a453-a87b73798d61/16384')
  assert not C.noo('light-speed')
  reference = C.model_spec('flip-flop')
  for field in ('input_shapes', 'output_shapes', 'output_slices', 'frame_skip'):
    assert spec.to_dict()[field] == reference[field]
  output = parse_outputs(Parser(), spec, np.zeros(spec.output_nelem, np.float32))
  assert output['plan'].shape == (1, 33, 15)


def test_light_speed_v2_has_its_own_identity_and_matching_state_contract():
  import numpy as np
  from jetlink.spec import ModelSpec
  from jetlink.queues import StatefulQueues
  from jetlink.output_projection import eligible
  from openpilot.selfdrive.modeld.jetlink.contracts import validate_model_spec, parse_outputs, model_name
  from openpilot.selfdrive.modeld.parse_model_outputs import Parser

  spec = ModelSpec.from_dict(C.model_spec('light-speed-2'))
  assert validate_model_spec(spec) is spec
  assert spec.sha256 == '909a140019050a9d7f00db22dd4f4085928d2af9474a82244672ddab964f95a8'
  assert spec.nbytes == 768749892 and not eligible(spec)
  assert spec.checkpoint.endswith('ea2f516f-f758-42be-a245-913bb818a64f')
  assert model_name(spec) == 'Light speed v2 (ea2f516f)' and not C.noo('light-speed-2')
  assert C.DEFAULT == 'n16' and C.model_spec('light-speed')['sha256'] != spec.sha256
  for field in ('input_shapes', 'output_shapes', 'output_slices', 'frame_skip'):
    assert spec.to_dict()[field] == C.model_spec('light-speed')[field]
  assert parse_outputs(Parser(), spec, np.zeros(spec.output_nelem, np.float32))['plan'].shape == (1, 33, 15)
  destination = {name: np.zeros(shape, np.float16 if name in ('new_img', 'state_img_q') else np.float32)
                 for name, shape in spec.input_shapes.items()}
  queues = StatefulQueues(spec, destination)
  image = np.arange(spec.warped_nbytes, dtype=np.uint8).reshape(spec.warped_shape)
  queues.step_into(image, np.zeros(spec.packed_nelem, np.float32), destination)
  np.testing.assert_array_equal(destination['new_img'], image.astype(np.float16))
  queues.feedback({name: np.ones(shape, destination[name.removeprefix('next_')].dtype
                    if name.startswith('next_') else np.float32) for name, shape in spec.output_shapes.items()})
  assert all(np.all(value == 1) for value in queues.state.values())
  queues.reset()
  assert all(not np.any(value) for value in queues.state.values())


def test_fairy_tale_v1_1_uses_its_exact_checkpoint_and_operational_contract():
  from jetlink.spec import ModelSpec
  from openpilot.selfdrive.modeld.jetlink.contracts import model_name, validate_model_spec

  key = 'fairy-tale-v1-1'
  entry = C.catalog()[key]
  pin = C.model_spec(key)
  spec = ModelSpec.from_dict(pin)
  assert validate_model_spec(spec) is spec and not C.noo(key)
  assert spec.sha256 == 'be6030a8b0c6a5a0d8b77675c6f1bd652ccfc32c818fbb914b2bc4a8799345b7'
  assert spec.nbytes == 766137036
  assert spec.checkpoint.endswith('3f1a78e6-9a79-4d85-b796-1cd573bd5a3a/32768')
  assert model_name(spec) == 'Fairy Tale v1.1 (3f1a78e6)'
  assert json.loads((C.DIRECTORY / (key + '-egpu.json')).read_text()) == entry['egpu']
  reference = C.model_spec('light-speed-2')
  assert all(pin[field] == reference[field] for field in ('input_shapes', 'output_shapes', 'output_slices', 'frame_skip'))


@pytest.mark.parametrize('key', ['ctv3m', 'light-speed', 'light-speed-2', 'fairy-tale-v1-1', 'springbok', 'impala'])
def test_missing_pv5_pin_does_not_fall_back_to_another_models_signed_host(store, key):
  import os
  import subprocess
  code = '''
import sys
from pathlib import Path
from openpilot.common import big_model_catalog as C
C.USB_PIN=C.storage()/'absent-usb-pin.json'
C.atomic_json(C.storage()/'boot-selection.json',{'boot':C.boot_id(),'selected':sys.argv[1]})
original=Path.is_file
Path.is_file=lambda p:p.as_posix()=='/TICI' or original(p)
from openpilot.common.jetson_model import selected_release
try:
  selected_release(C.storage()/'host_release.json',required=True)
except ValueError as e:
  assert 'matching PV5 USB package' in str(e)
else:
  raise AssertionError('another models signed host was selected')
'''
  subprocess.run([sys.executable, '-P', '-c', code, key],
                 env=dict(os.environ, PYTHONPATH=str(C.ROOT)), check=True)


def test_fresh_runtime_import_uses_same_model_for_both_backends(store):
  import os
  import subprocess
  code = '''
from pathlib import Path
from openpilot.common import big_model_catalog as C
# Exercise official multi-model delivery without the PV5-only package pin.
C.USB_PIN = C.storage() / 'absent-usb-pin.json'
C.select('flip-flop'); C.freeze_boot()
original = Path.is_file
Path.is_file = lambda path: path.as_posix() == '/TICI' or original(path)
from openpilot.common.jetson_model import read_spec, selected_release
from openpilot.selfdrive.modeld.big_model import DEFAULT_MANIFEST_URL, fetch_manifest
assert fetch_manifest(DEFAULT_MANIFEST_URL).sha256 == C.catalog()['flip-flop']['egpu']['sha256']
assert read_spec() == C.model_spec('flip-flop')
assert selected_release(C.storage() / 'host_release.json', required=True)['model']['sha256'] == read_spec()['sha256']
C.select('n16')
assert read_spec() == C.model_spec('flip-flop')
assert C.effective_id() == 'flip-flop'
'''
  subprocess.run([sys.executable, '-P', '-c', code], env=dict(os.environ, PYTHONPATH=str(C.ROOT)), check=True)


def test_fresh_pv5_runtime_matches_preserved_usb_package(store):
  import os
  import subprocess
  code = '''
from pathlib import Path
from openpilot.common import big_model_catalog as C
assert 'n16' in C.available()
assert C.freeze_boot() == 'n16'
original = Path.is_file
Path.is_file = lambda path: path.as_posix() == '/TICI' or original(path)
from openpilot.common.jetson_model import read_spec, selected_release
spec = read_spec()
assert spec == C.model_spec('n16')
release = selected_release(C.USB_PIN.with_name('host_release.json'), required=True)
assert release['model']['sha256'] == spec['sha256']
assert release['model']['size'] == spec['nbytes']
assert C.effective_id() == 'n16'
'''
  subprocess.run([sys.executable, '-P', '-c', code], env=dict(os.environ, PYTHONPATH=str(C.ROOT)), check=True)


@pytest.mark.parametrize('key', ['n16', 'flip-flop', 'ctv3m', 'light-speed', 'light-speed-2', 'fairy-tale-v1-1', 'springbok', 'impala'])
def test_published_pv5_selection_uses_frozen_models_own_usb_release(store, key):
  import os
  import subprocess
  code = '''
import sys
from pathlib import Path
from openpilot.common import big_model_catalog as C
key=sys.argv[1]
assert set(C.available()) == {'n16','flip-flop','ctv3m','light-speed','light-speed-2','fairy-tale-v1-1','n16-kr-v8','springbok', 'impala', 'springbock', 'springbock-noo-v8'}
C.select(key)
assert C.freeze_boot() == key
original=Path.is_file
Path.is_file=lambda path: path.as_posix() == '/TICI' or original(path)
from openpilot.common.jetson_model import read_spec,selected_release
from openpilot.selfdrive.modeld.big_model import DEFAULT_MANIFEST_URL,fetch_manifest
if 'egpu' in C.catalog()[key]:
  assert fetch_manifest(DEFAULT_MANIFEST_URL).sha256 == C.catalog()[key]['egpu']['sha256']
else:
  assert not DEFAULT_MANIFEST_URL
release=selected_release(C.USB_PIN.with_name('host_release.json'),required=True)
assert release == C.usb_release(key)
assert release['model']['sha256'] == read_spec()['sha256'] == C.model_spec(key)['sha256']
assert release['model']['size'] == read_spec()['nbytes']
C.select('flip-flop' if key=='n16' else 'n16')
assert C.effective_id() == key
assert selected_release(C.USB_PIN.with_name('host_release.json'),required=True)==release
'''
  subprocess.run([sys.executable, '-P', '-c', code, key],
                 env=dict(os.environ, PYTHONPATH=str(C.ROOT)), check=True)


def retire(monkeypatch, *keys):
  models = C.catalog()
  for key in keys:
    models[key]['retired'] = True
  monkeypatch.setattr(C, 'catalog', lambda: models)


def test_retirement_preserves_running_boot_and_falls_back_next_boot(store, monkeypatch):
  C.atomic_json(store / 'selection.json', {'selected': 'md-v3'})
  C.atomic_json(store / 'boot-selection.json', {'selected': 'md-v3', 'boot': C.boot_id()})
  retire(monkeypatch, 'md-v3')
  assert C.effective_id() == C.freeze_boot() == 'md-v3'
  assert C.preferences()['selected'] == 'n16'
  assert 'md-v3' not in C.available()
  with pytest.raises(ValueError):
    C.select('md-v3')
  offroad = SimpleNamespace(get_bool=lambda key: key == 'IsOffroad')
  assert library.reconcile_retired(offroad) == []
  monkeypatch.setattr(C, 'boot_id', lambda: 'next-boot')
  assert C.freeze_boot() == 'n16'
  assert library.reconcile_retired(offroad) == ['md-v3']


def test_curated_retirement_only_deletes_offroad_after_active_transition(store, monkeypatch):
  C.freeze_boot()
  retire(monkeypatch, 'md-v3')
  target = library.paths('md-v3')[0]
  target.write_bytes(b'old')
  keep = store / 'keep.txt'
  keep.write_text('keep')
  onroad = SimpleNamespace(get_bool=lambda key: key == 'IsOnroad')
  offroad = SimpleNamespace(get_bool=lambda key: key == 'IsOffroad')
  assert library.reconcile_retired(onroad) == [] and target.exists()
  C.atomic_json(store / 'state.json', {'active': C.catalog()['md-v3']['egpu']})
  assert library.reconcile_retired(offroad) == [] and target.exists()
  C.atomic_json(store / 'state.json', {'active': C.catalog()['n16']['egpu']})
  assert library.reconcile_retired(offroad) == ['md-v3']
  assert not target.exists() and keep.read_text() == 'keep'
  assert C.read_json(store / 'jetson-delete.json')['models'] == ['md-v3']
  assert 'md-v3' not in {m['id'] for m in library.status()['models']}


def test_hidden_preferences_migrate_to_full_curated_list(store):
  C.atomic_json(store / 'selection.json', {'selected': 'n16', 'hidden': ['md-v3', 'flip-flop']})
  assert {m['id'] for m in library.status()['models']} == set(C.available())


def test_retired_alias_never_deletes_available_flip_onnx(store, monkeypatch):
  C.freeze_boot()
  C.select('flip-flop')
  retire(monkeypatch, 'md-v3')
  library._remove_cache('md-v3')
  sent = []
  reply = {'models': {}, 'deleted': []}
  client = SimpleNamespace(_next_seq=lambda: 1, t=SimpleNamespace(send_json=lambda *args: sent.append(args)),
                           _expect=lambda *args: SimpleNamespace(payload=json.dumps(reply).encode()))
  wire.Client({wire.CAPABILITY: True})._exchange(client)
  assert sent[-1][2] == {'delete': []}
  assert C.read_json(store / 'jetson-delete.json')['models'] == []
  C.select('n16')
  reply['deleted'] = []
  wire.Client({wire.CAPABILITY: True})._exchange(client)
  assert sent[-1][2] == {'delete': []}
  assert C.read_json(store / 'jetson-delete.json')['models'] == []


@pytest.mark.parametrize('mode', [0, 1, 2, 3, 4])
@pytest.mark.parametrize('legacy_v4', [0, 1])
def test_parallax_signed_boot_selection(store, monkeypatch, mode, legacy_v4):
  from openpilot.common import jetson_model as jet
  from update_host import validate_manifest, verify_signature
  from pathlib import Path
  original = Path.is_file
  monkeypatch.setattr(Path, 'is_file', lambda path: path.as_posix() == '/TICI' or original(path))
  setting = [mode, legacy_v4]
  monkeypatch.setitem(sys.modules, 'openpilot.common.params', SimpleNamespace(
    Params=lambda: SimpleNamespace(get_int=lambda key: {'CarrotCruiseMode': setting[0], 'CarrotParallaxV4': setting[1]}.get(key, 0))))
  assert C.freeze_boot() == 'n16'
  assert C.parallax_profile() is None
  C.select('springbock')
  monkeypatch.setattr(C, 'boot_id', lambda: 'spring')
  C.freeze_boot()
  setting[0] = 0 if mode in (1, 2, 3) else 2
  setting[1] = 1 - legacy_v4
  C.freeze_boot()
  pin = jet.selected_release(store / 'host_release.json', required=True)
  validate_manifest(pin)
  verify_signature(pin)
  assert pin['model']['sha256'] == jet.read_spec()['sha256']
  assert pin['model']['size'] == jet.read_spec()['nbytes']
  assert (C.parallax_profile() is not None) == (mode in (1, 2, 3))
  expected = 'parallax-release.json' if mode in (1, 2, 3) else 'springbock-release.json'
  assert pin == C.read_json(C.DIRECTORY / expected)
  if mode in (1, 2, 3):
    from openpilot.selfdrive.modeld.jetlink.contracts import model_name
    assert model_name(SimpleNamespace(sha256=pin['model']['sha256'])).endswith('V4.2.25')
  monkeypatch.setattr(C, 'boot_id', lambda: 'next')
  C.freeze_boot()
  assert C.parallax_profile() == (C.signed_parallax() if setting[0] == 2 else None)


def test_old_parallax_pin_is_ignored_until_reboot(store, monkeypatch):
  C.select('springbock')
  monkeypatch.setattr(C, 'parallax_requested', lambda: True)
  previous = dict(C.signed_parallax(), source_commit='5e07b2ef9b425cc998a0e767c5f6b3a29dc6a617')
  C.atomic_json(store / 'boot-selection.json', {
    'boot': C.boot_id(), 'selected': 'springbock', 'parallax': previous, 'parallax_v4': True,
  })
  C.freeze_boot()
  assert C.parallax_profile() is None
  monkeypatch.setattr(C, 'boot_id', lambda: 'next')
  C.freeze_boot()
  assert C.parallax_profile() == C.signed_parallax()
  assert 'parallax_v4' not in C.read_json(store / 'boot-selection.json')


@pytest.mark.parametrize('pv5_usb', [False, True])
def test_v8_explicit_boot_and_rollback(store, monkeypatch, pv5_usb):
  from pathlib import Path
  from update_host import validate_manifest, verify_signature
  from openpilot.common import jetson_model as jet

  if pv5_usb:
    C.USB_PIN.write_text(json.dumps(pv5_manifest()))
  original = Path.is_file
  monkeypatch.setattr(Path, 'is_file', lambda path: path.as_posix() == '/TICI' or original(path))
  pin_path = C.USB_PIN.with_name('host_release.json')
  assert C.signed_parallax(noo=True) is not None
  with monkeypatch.context() as unsigned:
    read_json = C.read_json
    unsigned.setattr(C, 'read_json', lambda path: {} if path.name == 'noo-release.json' else read_json(path))
    assert 'springbock-noo-v8' not in C.available()
  monkeypatch.setattr(C, 'parallax_requested', lambda: True)
  C.select('springbock')
  C.freeze_boot()
  C.select('springbock-noo-v8')
  assert C.parallax_profile() == C.signed_parallax()
  monkeypatch.setattr(C, 'boot_id', lambda: 'second')
  assert C.freeze_boot() == 'springbock-noo-v8'
  assert C.parallax_profile() == C.signed_parallax(noo=True) != C.signed_parallax()
  assert C.noo(C.effective_id())
  assert jet.selected_release(pin_path, required=True) == C.signed_parallax(noo=True)
  assert jet.read_spec() == C.model_spec('springbock-noo-v8')
  validate_manifest(C.parallax_profile())
  verify_signature(C.parallax_profile())
  with monkeypatch.context() as invalid:
    invalid.setattr(C, 'parallax_profile', lambda: None)
    assert jet.selected_release(pin_path) is None
    with pytest.raises(ValueError, match='matching boot profile'):
      jet.selected_release(pin_path, required=True)
  C.select('springbock')
  assert C.freeze_boot() == 'springbock-noo-v8'
  monkeypatch.setattr(C, 'boot_id', lambda: 'third')
  assert C.freeze_boot() == 'springbock'
  assert C.parallax_profile() == C.signed_parallax()
  assert jet.selected_release(pin_path, required=True) == C.signed_parallax()


def test_v8_wire_and_clear():
  import time
  import numpy as np
  from openpilot.selfdrive.modeld.jetlink.noo_v8 import Navigation, px
  nav = Navigation()
  wire = np.zeros(px.PIXELS.stop, np.float32)
  nav.views['nav_map'][:] = np.arange(256)
  nav.views['navigation'][10] = 1.
  nav.pack(wire, (77, 1, time.monotonic_ns() + 10**9), (1, 10**9, 5., .03))
  assert nav.route == (77, 10)
  assert np.array_equal(wire[px.PIXELS].astype('<u2').view(np.uint8).reshape(256, 256), nav.views['nav_map'])
  row = np.zeros(px.REPLY, np.float32)
  assert nav.predict(row)[0] is not None
  nav.pack(wire, None, None)
  assert not wire.any() and nav.route is None and nav.predict(row) is None


def test_v8_map_exact_usb_roundtrip():
  import numpy as np
  from openpilot.selfdrive.modeld.jetlink.noo_v8 import px
  from jetlink.spec import ModelSpec
  spec = ModelSpec.from_dict(C.model_spec('springbock-noo-v8'))
  buf = np.zeros(spec.packed_nelem + px.PIXELS.stop, np.float32)
  original = memoryview(buf).cast('B')
  empty = b''.join(px.compact_noo(original, spec))
  assert bytes(px.expand_noo(empty, spec)) == original
  buf[spec.packed_nelem + px.ROUTE.start] = 43.
  buf[-32768:] = np.arange(32768) * 2 + 1
  packed = b''.join(px.compact_noo(original, spec))
  assert len(packed) == len(empty) + 65536
  assert bytes(px.expand_noo(packed, spec)) == original
  for bad in (empty + b'x', packed[:-65536], packed[:-1], packed + b'0'):
    with pytest.raises(ValueError):
      px.expand_noo(bad, spec)


def test_steering_study_needs_explicit_consent_and_reboot(store, monkeypatch):
  from pathlib import Path
  from openpilot.common import jetson_model as jet
  from update_host import validate_manifest, verify_signature

  real_file, read = Path.is_file, Path.read_text
  monkeypatch.setattr(Path, 'is_file', lambda path: path.as_posix() == '/TICI' or real_file(path))
  device = '/sys/firmware/devicetree/base/model'
  state = {'CarrotCruiseMode': 3, 'CarrotResearchMode': False, 'DisableLogging': False, 'device': 'mici'}
  monkeypatch.setattr(Path, 'read_text', lambda path, *a, **kw: 'comma ' + state['device'] + '\x00'
                      if path.as_posix() == device else read(path, *a, **kw))
  params = SimpleNamespace(get_bool=state.__getitem__, get_int=state.__getitem__)
  monkeypatch.setitem(sys.modules, 'openpilot.common.params', SimpleNamespace(Params=lambda: params))
  C.select('springbock-noo-v8')
  normal = C.signed_parallax(noo=True)
  assert not C.study_requested()
  C.freeze_boot()
  assert C.parallax_profile() == normal and not C.study_active()
  state['CarrotResearchMode'] = True
  assert C.study_requested()
  C.freeze_boot()
  assert C.parallax_profile() == normal and not C.study_active()
  for key, bad in [('DisableLogging', True), ('CarrotCruiseMode', 0), ('device', 'tici')]:
    old, state[key] = state[key], bad
    assert not C.study_requested()
    state[key] = old
  trial = C.signed_parallax(noo=True, study=True)
  assert trial is not None
  validate_manifest(trial)
  verify_signature(trial)
  assert trial['model'] == normal['model'] and trial['source_commit'] != normal['source_commit']
  monkeypatch.setattr(C, 'boot_id', lambda: 'opt-in')
  C.freeze_boot()
  assert jet.selected_release(store / 'host_release.json', required=True) == trial
  assert C.study_active()
  state['CarrotResearchMode'] = False
  assert not C.study_requested()
  C.freeze_boot()
  assert C.parallax_profile() == trial
  monkeypatch.setattr(C, 'boot_id', lambda: 'opt-out')
  C.freeze_boot()
  assert C.parallax_profile() == normal and not C.study_active()
  state['CarrotResearchMode'] = True
  C.select('springbock')
  monkeypatch.setattr(C, 'boot_id', lambda: 'regular')
  C.freeze_boot()
  assert C.parallax_profile() == C.signed_parallax() and not C.study_active()

  C.select('springbock-noo-v8')
  # The ordinary study cannot select the lab via backup, settings or a stale token.
  token = C.storage() / 'shadow-lab-v1'
  token.write_bytes(b'invalid')
  assert not C.lab_consent()
  token.write_bytes(b'windows+local-features-v1')
  monkeypatch.setattr(C, 'boot_id', lambda: 'camera-lab')
  C.freeze_boot()
  lab = C.signed_parallax(noo=True, study=True, lab=True)
  assert lab is not None and lab != trial and C.lab_active() and not C.study_active()
  verify_signature(lab)
  validate_manifest(lab)
  assert jet.selected_release(store / 'host_release.json', required=True) == lab
  token.unlink()
  assert not C.lab_active()
  monkeypatch.setattr(C, 'boot_id', lambda: 'no-study-manifest')
  reader = C.read_json
  monkeypatch.setattr(C, 'read_json', lambda path: {} if path.name == 'noo-study-release.json' else reader(path))
  C.freeze_boot()
  assert C.parallax_profile() == normal and not C.study_active()
