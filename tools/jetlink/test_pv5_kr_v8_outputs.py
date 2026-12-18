"""Focused parser/ABI regression for the PV5 N16 KR v8 model variant.

Run from an openpilot checkout after n16-kr-v8.json is added:
  pytest -q <path-to-this-file>
"""
import json
from pathlib import Path

import numpy as np
import pytest

from jetlink.spec import ModelSpec
from jetlink import output_projection
from openpilot.selfdrive.modeld.jetlink.contracts import parse_outputs, validate_model_spec
from openpilot.selfdrive.modeld.output_validation import NonFiniteModelOutput
from openpilot.selfdrive.modeld.parse_model_outputs import Parser


def _repo_root():
  for candidate in (Path.cwd(), *Path.cwd().parents):
    if (candidate / 'openpilot/selfdrive/modeld/model_catalog/n16-kr-v8.json').is_file():
      return candidate
  raise RuntimeError('run pytest from the checkout containing n16-kr-v8.json')


@pytest.fixture(scope='module')
def specs():
  root = _repo_root()
  catalog = root / 'openpilot/selfdrive/modeld/model_catalog'
  v8 = ModelSpec.from_dict(json.loads((catalog / 'n16-kr-v8.json').read_text(encoding='utf-8')))
  n16 = ModelSpec.from_dict(json.loads((catalog / 'n16.json').read_text(encoding='utf-8')))
  return validate_model_spec(n16), validate_model_spec(v8)


def test_kr_v8_identity_and_complete_n16_io_temporal_contract(specs):
  n16, v8 = specs
  assert (v8.sha256, v8.nbytes) == (
    '82c9330e32bee3909aff9bd34461c51c2b2b4f5434ec06721b2b3b6332a4392e', 814591107)
  assert v8.frame_skip == n16.frame_skip == 4
  assert v8.input_shapes == n16.input_shapes
  assert v8.output_shapes == n16.output_shapes
  assert v8.output_slices == n16.output_slices
  assert set(v8.state_pairs) == set(n16.state_pairs)
  assert len(v8.state_pairs) == 5
  assert v8.input_shapes['nav_map'] == (1, 1, 256, 256)
  assert v8.input_shapes['navigation'] == (1, 47)
  # The legacy descriptor must never authorize a KR v8 compact reply.
  assert output_projection.kr_eligible(v8)
  assert not output_projection.kr_eligible(n16)
  assert not output_projection.eligible(v8)
  assert output_projection.eligible(n16)


def _distinct_output(spec):
  # Every parsed slice receives deterministic, nonconstant content. Keep logits
  # modest so softmax/sigmoid are finite and equivalent across model identities.
  output = np.random.default_rng(0x16C0).normal(0, 0.2, spec.output_nelem).astype(np.float32)
  return output


def test_kr_v8_full_output_parses_identically_to_n16_with_real_values(specs):
  n16, v8 = specs
  raw = _distinct_output(v8)
  assert np.any(raw != 0)
  baseline = parse_outputs(Parser(), n16, raw.copy())
  candidate = parse_outputs(Parser(), v8, raw.copy())
  assert baseline.keys() == candidate.keys()
  for name in baseline:
    np.testing.assert_array_equal(candidate[name], baseline[name], err_msg=name)
  assert candidate['plan'].shape == (1, 33, 15)
  assert candidate['action'].shape == (1, 4)
  assert np.ptp(candidate['plan']) > 0
  assert np.ptp(candidate['hidden_state']) > 0
  assert np.ptp(candidate['map_features']) > 0
  assert np.ptp(candidate['navigation_features']) > 0


@pytest.mark.parametrize('fault', ['short', 'long', 'nan', 'positive_infinity', 'negative_infinity'])
def test_kr_v8_rejects_bad_complete_output(fault, specs):
  _, v8 = specs
  raw = _distinct_output(v8)
  if fault == 'short':
    raw = raw[:-1]
  elif fault == 'long':
    raw = np.concatenate((raw, np.zeros(1, np.float32)))
  elif fault == 'nan':
    raw[10] = np.nan
  elif fault == 'positive_infinity':
    raw[10] = np.inf
  else:
    raw[10] = -np.inf
  if fault in ('nan', 'positive_infinity', 'negative_infinity'):
    with pytest.raises(NonFiniteModelOutput):
      parse_outputs(Parser(), v8, raw)
  else:
    with pytest.raises((ValueError, IndexError)):
      parse_outputs(Parser(), v8, raw)


def test_kr_v8_rejects_n16_compact_prefix_instead_of_fabricating_state(specs):
  _, v8 = specs
  # A short prefix without explicit KR negotiation must still be rejected.
  with pytest.raises(ValueError, match='projected Jetlink output contract'):
    parse_outputs(Parser(), v8, np.zeros(output_projection.COUNT, np.float32))


def test_v8_on_pv5_without_preloading_and_legacy_cache(tmp_path, monkeypatch):
  from openpilot.cereal import car
  from openpilot.common import big_model_catalog as catalog
  from openpilot.selfdrive.modeld import model_library
  from tools.jetlink import usb_release_client as sender
  import hashlib

  key = 'n16-kr-v8'
  pin = catalog.usb_release(key)
  assert pin['model']['sha256'] == catalog.model_spec(key)['sha256']
  assert pin['source_commit'] != catalog.usb_release('n16')['source_commit']
  assert model_library.paths(key) == []
  assert catalog.noo(key) and 'egpu' not in catalog.catalog()[key]
  is_file = Path.is_file
  monkeypatch.setattr(Path, 'is_file', lambda path: str(path) == '/TICI' or is_file(path))
  monkeypatch.setenv('CARROT_BIG_MODEL_DIR', str(tmp_path))
  cp_file = tmp_path / 'CarParamsPersistent'
  original = Path.open
  monkeypatch.setattr(Path, 'open', lambda p, *a, **kw: original(cp_file if str(p) == '/data/params/d/CarParamsPersistent' else p, *a, **kw))
  assert key not in catalog.available()
  for car_id, not_car, expected in [('KIA_EV6', False, False), ('KIA_PV5', True, False), ('KIA_PV5', False, True)]:
    cp_file.write_bytes(car.CarParams.new_message(brand='hyundai', carFingerprint=car_id, notCar=not_car).to_bytes())
    assert (key in catalog.available()) is expected
  catalog.select(key)
  assert catalog.freeze_boot() == key
  pair = {}
  for kind in ('bundle', 'model'):
    data = kind.encode()
    sha = hashlib.sha256(data).hexdigest()
    pair[kind] = dict(sha256=sha, size=len(data), url='https://offline.invalid/' + sha)
    (tmp_path / sha).write_bytes(data)
    assert sender.asset(pair[kind], tmp_path, lambda: True).read_bytes() == data
  model = tmp_path / pair['model']['sha256']
  model.write_bytes(b'wrong')
  monkeypatch.setattr(sender.urllib.request, 'urlopen', lambda *a, **kw: pytest.fail('offline pair must not use HTTP'))
  with pytest.raises(ValueError, match='corrupt offline'):
    sender.asset(pair['model'], tmp_path, lambda: True)
  model.unlink()
  assert key in catalog.available()


def test_v8_keeps_model_identity_but_updates_old_host():
  from openpilot.common import big_model_catalog as catalog
  from tools.jetlink import usb_release_client as sender
  key = 'n16-kr-v8'
  current = catalog.read_json(catalog.USB_DIRECTORY / 'pv5-usb-n16-kr-v8.json')
  previous = catalog.read_json(catalog.USB_DIRECTORY / 'previous-usb-n16-kr-v8.json')
  assert all(current['model'][field] == previous['model'][field] for field in ('sha256', 'size'))
  assert current['source_commit'] != previous['source_commit']
  assert current['model']['url'] == sender.KR_REGISTRY
  assert sender.HOST_INDEX.fullmatch(current['bundle']['url'])
  assert current['bundle']['url'] == catalog.usb_release('n16')['bundle']['url']
  assert current['bundle']['sha256'] != catalog.usb_release('n16')['bundle']['sha256']
  assert catalog.usb_release(key) == current


def test_kr_registry_pinned_and_permission_rechecked(monkeypatch):
  import io
  import hashlib
  from tools.jetlink import usb_release_client as sender
  from openpilot.common import big_model_catalog as catalog
  item = catalog.usb_release('n16-kr-v8')['model']
  url = 'https://lunabox.myqnapcloud.com/share.cgi?example'
  data = (item['sha256'] + ' N16 KR v8 (carrot) url: "' + url + '"').encode()
  def fake_open(request, timeout):
    assert request == sender.KR_REGISTRY
    response = io.BytesIO(data)
    response.url = request
    return response
  monkeypatch.setattr(sender.urllib.request, 'urlopen', fake_open)
  with pytest.raises(ValueError, match='registry'):
    sender.download_url(item, lambda: True)
  monkeypatch.setattr(sender, 'KR_REGISTRY_HASH', hashlib.sha256(data).hexdigest())
  assert sender.download_url(item, lambda: True) == url
  with pytest.raises(sender.PermissionLost):
    sender.download_url(item, iter([True, False]).__next__)
  with pytest.raises(ValueError, match='source'):
    sender.download_url(dict(item, sha256='0' * 64), lambda: True)


def test_v8_boot_freeze_and_no_egpu(tmp_path, monkeypatch):
  import os
  import subprocess
  import sys
  from openpilot.common import big_model_catalog as catalog
  code = """
from pathlib import Path
from openpilot.common import big_model_catalog as C
from openpilot.common.jetson_model import selected_release, read_spec
C.select('n16-kr-v8')
assert C.freeze_boot() == 'n16-kr-v8'
original = Path.is_file
Path.is_file = lambda p: p.as_posix() == '/TICI' or original(p)
from openpilot.selfdrive.modeld import big_model as big
assert not big.DEFAULT_MANIFEST_URL
assert big.selected_manifest() is None
assert selected_release(C.USB_PIN.with_name('host_release.json'), required=True)['model']['sha256'] == read_spec()['sha256']
assert 'n16-kr-v8' not in C.available()
C.select('n16')
assert C.effective_id() == 'n16-kr-v8'
"""
  subprocess.run([sys.executable, '-P', '-c', code], check=True,
                 env=dict(os.environ, PYTHONPATH=str(catalog.ROOT), CARROT_BIG_MODEL_DIR=str(tmp_path)))
