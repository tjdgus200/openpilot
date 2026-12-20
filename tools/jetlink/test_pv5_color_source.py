"""Parked/offroad PC update over the real USB receiver and a synthetic transport."""
import hashlib
import io
import json
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import pv5_lane_runtime as runtime
from test_usb_sha256 import Wire, cache_assets, env, installed  # noqa: F401 -- shared root-owned fixtures
from openpilot.selfdrive.modeld.jetlink import startup
from tools.jetlink import pv5_color_source as source, usb_release as usb, usb_release_client as sender  # noqa: TID251


def test_release_scope_and_descriptor():
  release = {'delivery': 'usb', 'profile': 'jetson-pv5-color-test', 'runtime': usb.RUNTIME, 'source_commit': 'b' * 40}
  record = usb.validate(source.source_manifest(release))
  assert record['source_commit'] == source.UPSTREAM_COMMIT
  assert source.UPSTREAM_COMMIT in record['model']['url']
  assert source.MODEL_SHA == runtime.MODEL_SHA and source.MODEL_BYTES == runtime.MODEL_BYTES
  data = source.DESCRIPTOR.read_bytes()
  assert (len(data), hashlib.sha256(data).hexdigest()) == (record['bundle']['size'], record['bundle']['sha256'])
  with tarfile.open(fileobj=io.BytesIO(data)) as archive:
    assert archive.getnames() == ['PV5-LANE-OBSERVER.txt'] and archive.getmembers()[0].isreg()
  assert source.source_manifest(dict(release, delivery='local')) is None
  assert source.source_manifest(dict(release, profile='jetson-pv5-old')) is None
  assert source.source_manifest(dict(release, profile=source.PROFILE)) is None


def test_all_current_selector_pins_provision_the_original_color_weights():
  from openpilot.common import big_model_catalog as catalog
  for key in catalog.available():
    release = catalog.usb_release(key)
    if key in ('springbock', 'springbock-noo-v8'):
      # Both explicit stock selections use the signed host, not a PV5 USB package.
      assert release is None
      assert catalog.signed_parallax(noo=key == 'springbock-noo-v8') is not None
      continue
    record = usb.validate(source.source_manifest(release))
    assert record['model'] == {'size': source.MODEL_BYTES, 'sha256': source.MODEL_SHA, 'url': source.MODEL_URL}
    assert release['source_commit'] in record['bundle']['url']


@pytest.mark.parametrize('resume', [False, True])
@pytest.mark.parametrize('fault', ['', 'digest', 'missing', 'revoked', 'disconnect'])
def test_stopped_release_registration(installed, monkeypatch, resume, fault):  # noqa: F811
  model = b'fixture-lane-observer'
  cache = cache_assets(installed)
  release = dict(installed.value, profile='jetson-pv5-color-test')
  sha = hashlib.sha256(model).hexdigest()
  for module in (source, runtime):
    monkeypatch.setattr(module, 'MODEL_SHA', sha)
    monkeypatch.setattr(module, 'MODEL_BYTES', len(model))
  monkeypatch.setattr(runtime, 'CATALOG_ROOT', installed.root)
  monkeypatch.setattr(startup, 'selected_release', lambda *a, **k: release)
  monkeypatch.setitem(sys.modules, 'openpilot.common.params', NS(Params=lambda: object()))
  permitted, live = [True], [True]
  monkeypatch.setattr(startup, 'Permission', lambda *_a, **_k: NS(allowed=lambda: permitted[0]))
  http = []
  def download(url, **kwargs):
    http.append(url)
    assert url == source.MODEL_URL
    if fault == 'missing':
      from urllib.error import HTTPError
      raise HTTPError(url, 404, 'missing', {}, None)
    if fault == 'revoked':
      permitted[0] = False
    if fault == 'disconnect':
      live[0] = False
    reply = io.BytesIO(b'x' * len(model) if fault == 'digest' else model)
    reply.url = url
    return reply
  monkeypatch.setattr(sender.urllib.request, 'urlopen', download)
  upload = sender.upload
  monkeypatch.setattr(sender, 'upload', lambda client, value, _cache, allowed, progress, **kw:
                      upload(client, value, cache, allowed, progress, **kw))
  peer = {'carrot_host': 'jetson', startup.CAPABILITY: True, usb.SHA256_CAPABILITY: True, usb.RESUME_CAPABILITY: resume}
  wire = Wire()
  selected = []
  select = wire.session.gate.select
  def selecting(value):
    selected.append(value)
    return select(value)
  monkeypatch.setattr(wire.session.gate, 'select', selecting)
  try:
    with pytest.raises(ConnectionError, match='USB setup|disconnected' if fault in ('revoked', 'disconnect') else 'reconnecting'):
      startup.wait_for_boot_update(wire.client, peer, None, lambda: live[0], lambda *a, **kw: None,
                                   sleep=lambda _: live.__setitem__(0, False))
    assert selected == ([] if fault in ('revoked', 'disconnect') else [release])
    assert http == [source.MODEL_URL]
    assert usb.registered(installed.root, release)
    assert (installed.root / 'current').resolve() == installed.previous
    assert not (installed.root / 'updates/pending.json').exists()
    observer = source.source_manifest(release)
    assert usb.registered(installed.root, observer) == (not fault)
    if not fault:
      assert runtime.registered_source() == model
      before = len(wire.kinds)
      assert source.register(wire.client, release, cache, lambda: True, lambda *a: None, resume=resume)
      assert wire.kinds[before:] == [usb.BEGIN_RESUME if resume else usb.BEGIN]
      assert http == [source.MODEL_URL]
      directory = installed.root / 'local-releases' / source.PROFILE
      (directory / 'model.onnx').write_bytes(b'x' * len(model))
      with pytest.raises(ValueError, match='digest'):
        runtime.registered_source()
      (directory / 'model.onnx').write_bytes(model)
      record = json.loads((directory / 'record.json').read_text())
      (directory / 'record.json').write_text(json.dumps(dict(record, source_commit='0' * 40)))
      with pytest.raises(ValueError, match='registration'):
        runtime.registered_source()
  finally:
    wire.session.close()
