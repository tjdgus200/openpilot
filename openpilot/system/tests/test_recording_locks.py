import ast
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from openpilot.system.loggerd.boot_cleanup import BOOT_MARKER, clear_recording_locks

pytestmark = pytest.mark.skipif(not hasattr(os, 'O_NOFOLLOW'), reason='Linux device filesystem')


@pytest.fixture
def recording(tmp_path):
  root = tmp_path / 'realdata'
  segment = root / '0000132d--28a64d65ef--3'
  segment.mkdir(parents=True)
  shm = tmp_path / 'shm'
  shm.mkdir()
  proc = tmp_path / 'proc'
  proc.mkdir()
  return root, segment, shm, proc


def test_only_known_empty_recording_markers_are_removed(recording):
  root, segment, shm, proc = recording
  for name in ('rlog.lock', 'fcamera.hevc.lock', 'ecamera.hevc.lock', 'dcamera.hevc.lock', 'qcamera.ts.lock'):
    (segment / name).touch()
  keep = dict.fromkeys(('rlog.zst', 'qlog.zst', 'fcamera.hevc', 'ecamera.hevc', 'dcamera.hevc', 'qcamera.ts', 'other.lock'), b'keep')
  for name, contents in keep.items():
    (segment / name).write_bytes(contents)
  for name in ('boot', 'crash', '0000132d--28a64d65ef--3.backup', 'other'):
    (root / name).mkdir()
    (root / name / 'rlog.lock').touch()
  legacy = root / '2024-01-02--03-04-05--12'
  legacy.mkdir()
  (legacy / 'rlog.lock').touch()
  assert clear_recording_locks(str(root) + '/', shm, proc=proc) == 6
  assert not (legacy / 'rlog.lock').exists()
  assert {p.name: p.read_bytes() for p in segment.iterdir()} == keep
  assert len(list(root.glob('*/rlog.lock'))) == 4


def test_one_attempt_per_boot(recording):
  root, segment, shm, proc = recording
  assert clear_recording_locks(root, shm, proc=proc) == 0
  live = segment / 'rlog.lock'
  live.touch()
  os.utime(live, (1, 1))
  assert clear_recording_locks(root, shm, proc=proc) == 0
  assert live.exists()
  next_boot = shm.parent / 'new-shm'
  next_boot.mkdir()
  assert clear_recording_locks(root, next_boot, proc=proc) == 1


def test_initial_cleanup_skips_when_previous_loggerd_is_alive(recording):
  root, segment, shm, proc = recording
  lock = segment / 'rlog.lock'
  lock.touch()
  writer = proc / '123'
  writer.mkdir()
  (writer / 'comm').write_bytes(b'loggerd\n')

  assert clear_recording_locks(root, shm, proc=proc) == 0
  assert (shm / BOOT_MARKER).exists()
  assert lock.exists()

  (writer / 'comm').unlink()
  assert clear_recording_locks(root, shm, proc=proc) == 0
  assert lock.exists()


def test_no_symlinks_special_files_hardlinks_or_nonempty_files(recording, tmp_path):
  root, segment, shm, proc = recording
  outside = tmp_path / 'outside'
  outside.mkdir()
  lock = outside / 'rlog.lock'
  lock.touch()
  (root / '0000132d--28a64d65ef--4').symlink_to(outside, target_is_directory=True)
  (segment / 'rlog.lock').symlink_to(lock)
  (segment / 'ecamera.hevc.lock').mkdir()
  os.mkfifo(segment / 'fcamera.hevc.lock')
  (segment / 'dcamera.hevc.lock').write_bytes(b'keep')
  os.link(lock, segment / 'qcamera.ts.lock')
  os.setxattr(segment, 'user.preserve', b'1')

  assert clear_recording_locks(root, shm, proc=proc) == 0
  assert lock.exists() and (segment / 'rlog.lock').is_symlink()
  assert os.getxattr(segment, 'user.preserve') == b'1'
  assert (segment / 'ecamera.hevc.lock').is_dir() and (segment / 'fcamera.hevc.lock').is_fifo()
  assert (segment / 'dcamera.hevc.lock').read_bytes() == b'keep'
  assert (segment / 'qcamera.ts.lock').samefile(lock)


def test_root_symlink_with_trailing_separator_is_not_traversed(recording, tmp_path):
  root, segment, shm, proc = recording
  lock = segment / 'rlog.lock'
  lock.touch()
  link = tmp_path / 'linked-root'
  link.symlink_to(root, target_is_directory=True)
  assert clear_recording_locks(str(link) + '/', shm, proc=proc) == 0
  assert lock.exists()


@pytest.mark.parametrize(('device', 'pv5', 'prepare', 'fail'), [
  (True, True, False, False),
  (False, True, False, False),
  (True, False, False, False),
  (True, True, True, False),
  (True, True, False, True),
])
def test_manager_cleans_before_workers_without_blocking_startup(recording, monkeypatch, device, pv5, prepare, fail):
  root, segment, shm, proc = recording
  (segment / 'rlog.lock').touch()
  if fail:
    proc.rmdir()
  if prepare:
    monkeypatch.setenv('PREPAREONLY', '1')
  else:
    monkeypatch.delenv('PREPAREONLY', raising=False)
  source = Path(__file__).parents[1] / 'manager/manager.py'
  main = next(n for n in ast.parse(source.read_text(encoding='utf-8')).body if isinstance(n, ast.FunctionDef) and n.name == 'main')
  init = main.body[0]
  assert isinstance(init, ast.Try) and 'release_boot_lock()' in ast.unparse(init.finalbody)
  at_release, errors = [], []
  env = {
    'os': os, 'AGNOS': device, 'manager_init': lambda: None, 'write_supported_cars_files': lambda: None,
    'release_boot_lock': lambda: at_release.append((segment / 'rlog.lock').exists()),
    'clear_recording_locks': lambda log_root, shm_root: clear_recording_locks(log_root, shm_root, proc=proc),
    'pv5_build_recovery_enabled': lambda: pv5,
    'Paths': SimpleNamespace(log_root=lambda: root, shm_path=lambda: shm),
    'cloudlog': SimpleNamespace(info=lambda msg: None, exception=errors.append),
  }
  exec(compile(ast.Module([init], type_ignores=[]), str(source), 'exec'), env)
  assert at_release == [not device or not pv5 or prepare or fail]
  assert bool(errors) == fail
