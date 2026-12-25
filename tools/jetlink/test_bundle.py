import hashlib
import io
import json
import subprocess
import sys
import tarfile

import pytest

import build_host_bundle as bundle
import pv5_lane_runtime as lane


def test_bundle_tracks_exact_commit_and_refuses_uncommitted_sources(tmp_path, monkeypatch):
  repo = tmp_path / 'repo'
  repo.mkdir()
  git = ['git', '-c', f'safe.directory={repo.as_posix()}', '-C', str(repo)]
  subprocess.run([*git, 'init', '-q'], check=True)
  (repo / 'host').mkdir()
  source = repo / 'host/server.py'
  source.write_text('print("ready")\n')
  subprocess.run([*git, 'add', '.'], check=True)
  subprocess.run([*git, '-c', 'user.name=Bundle Test', '-c', 'user.email=bundle@example.invalid',
                  '-c', 'commit.gpgsign=false', 'commit', '-qm', 'fixture'], check=True)
  expected_commit = subprocess.check_output([*git, 'rev-parse', 'HEAD']).decode().strip()
  output = tmp_path / 'host.tar.gz'
  monkeypatch.setattr(bundle, 'ROOT', repo)
  monkeypatch.setattr(bundle, 'PATHS', ['host'])
  monkeypatch.setattr(sys, 'argv', ['build_host_bundle.py', str(output)])
  bundle.main()
  manifest = json.loads(output.with_suffix('.gz.json').read_text())
  assert manifest['sha256'] == hashlib.sha256(output.read_bytes()).hexdigest()
  assert manifest['source_commit'] == expected_commit
  assert manifest['size'] == output.stat().st_size
  # Linux sha256sum treats a Windows CR as part of the archive filename.
  assert output.with_suffix('.gz.sha256').read_bytes() == (
    f"{manifest['sha256']}  {output.name}\n".encode())
  with tarfile.open(output) as archive:
    assert archive.extractfile('SOURCE_COMMIT').read().decode().strip() == expected_commit
    assert archive.extractfile('host/server.py').read() == b'print("ready")\n'
  source.write_text('print("uncommitted")\n')
  with pytest.raises(subprocess.CalledProcessError):
    bundle.main()
  source.write_text('print("ready")\n')
  (repo / 'host/new.py').write_text('uncommitted\n')
  with pytest.raises(RuntimeError, match='untracked'):
    bundle.main()


def test_private_lane_weight_cannot_leak_from_committed_tree():
  data = io.BytesIO()
  with tarfile.open(fileobj=data, mode='w') as source:
    bundle.add_bytes(source, bundle.LANE_MODEL_MEMBER, b'private')
  data.seek(0)
  with (tarfile.open(fileobj=data) as source, tarfile.open(fileobj=io.BytesIO(), mode='w') as target,
        pytest.raises(ValueError, match='private-lane-model')):
    bundle.export_members(source, target)


def test_private_lane_option_requires_pv5_catalog(tmp_path, monkeypatch):
  monkeypatch.setattr(sys, 'argv', ['build_host_bundle.py', str(tmp_path / 'host.tar.gz'),
                                   '--private-lane-model', str(tmp_path / 'private.onnx')])
  with pytest.raises(SystemExit) as error:
    bundle.main()
  assert error.value.code == 2


def test_pv5_bundle_includes_owner_weight_only_when_explicit(tmp_path, monkeypatch):
  spec_dir = 'openpilot/selfdrive/modeld/model_catalog'
  model_spec = spec_dir + '/n16.json'
  repo = tmp_path / 'repo'
  (repo / spec_dir).mkdir(parents=True)
  (repo / model_spec).write_bytes((bundle.ROOT / model_spec).read_bytes())
  (repo / spec_dir / 'catalog.json').write_text(json.dumps({'n16': {'jetson_spec': 'n16.json'}}))
  (repo / spec_dir / 'pv5-usb-n16.json').touch()
  git = ['git', '-C', str(repo)]
  subprocess.run([*git, 'init', '-q'], check=True)
  subprocess.run([*git, 'add', '.'], check=True)
  subprocess.run([*git, '-c', 'user.name=Bundle Test', '-c', 'user.email=bundle@example.invalid',
                  '-c', 'commit.gpgsign=false', 'commit', '-qm', 'fixture'], check=True)

  monkeypatch.syspath_prepend(str(bundle.ROOT / 'third_party/jetlink'))
  monkeypatch.setattr(bundle, 'ROOT', repo)
  monkeypatch.setattr(bundle, 'PATHS', [spec_dir])
  monkeypatch.setattr(bundle, 'radar_runtime_members', lambda _: {})
  private_input = tmp_path / 'local.onnx'
  private_input.write_bytes(b'test owner-supplied model')
  monkeypatch.setattr(lane, 'MODEL_BYTES', private_input.stat().st_size)
  monkeypatch.setattr(lane, 'MODEL_SHA', hashlib.sha256(private_input.read_bytes()).hexdigest())
  for private in (False, True):
    out = tmp_path / ('private.tar.gz' if private else 'public.tar.gz')
    args = ['build_host_bundle.py', str(out), '--model-spec', model_spec, '--radar-runtime-dir', str(repo)]
    if private:
      args.extend(['--private-lane-model', str(private_input)])
    monkeypatch.setattr(sys, 'argv', args)
    bundle.main()
    with tarfile.open(out) as archive:
      assert (bundle.LANE_MODEL_MEMBER in archive.getnames()) == private
      if private:
        assert archive.extractfile(bundle.LANE_MODEL_MEMBER).read() == private_input.read_bytes()
        assert archive.getmember('tools/jetlink/private_lane_model').mode == 0o755


def test_pv5_runtime_directories_survive_private_park_umask(tmp_path):
  import os
  import stat

  assets = {'radar-label-worker': (b'worker', 0o755),
            'notices/provenance.json': (b'{"source_sha256": {}}', 0o644),
            'notices/nested/LICENSE': (b'notice', 0o644)}
  output = tmp_path / 'candidate.tar.gz'
  with tarfile.open(output, 'w:gz') as target:
    bundle.export_radar_runtime(target, target, assets)
  with tarfile.open(output) as archive:
    names = archive.getnames()
    assert len(names) == len(set(names))
    for name in ('tools', 'tools/pv5_radar_labels', bundle.RADAR_RUNTIME_DIR,
                 bundle.RADAR_RUNTIME_DIR + '/notices', bundle.RADAR_RUNTIME_DIR + '/notices/nested'):
      member = archive.getmember(name)
      assert member.isdir() and member.mode == 0o755 and (member.uid, member.gid) == (0, 0)
    if os.name == 'posix':
      old = os.umask(0o077)
      try:
        from finalize_sd_image import extract_bundle
        extract_bundle(output, tmp_path / 'host')
      finally:
        os.umask(old)
      root = tmp_path / 'host' / bundle.RADAR_RUNTIME_DIR
      for directory in (root, root / 'notices', root / 'notices/nested'):
        assert stat.S_IMODE(directory.stat().st_mode) == 0o755
      for name, (data, mode) in assets.items():
        assert (root / name).read_bytes() == data
        assert stat.S_IMODE((root / name).stat().st_mode) == mode
