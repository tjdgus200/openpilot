import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import pytest

sys.path.insert(0, str(Path(__file__).parent))
import boot_display
import boot_status
import boot_update
import update_host


def test_boot_progress_is_local_and_resets_on_disconnect(tmp_path):
  gate = boot_update.Gate()
  session = boot_update.BootstrapSession(None, gate)
  session.usb_receiver = SimpleNamespace(directory=tmp_path, offsets=[100, 100],
                                        value={'bundle': {'size': 100}, 'model': {'size': 300}})
  session.usb_started = True
  assert session.display_status()['state'] == 'transferring'
  assert session.display_status()['fraction'] == .5
  assert gate.telemetry()['state'] == 'checking'
  gate.report('failed')
  assert session.display_status()['state'] == 'failed'
  gate.report('checking')
  session.attach(None)
  assert session.display_status()['state'] == 'checking'


@pytest.mark.parametrize('parked', [False, True])
def test_no_remembered_approval_on_first_boot_tick(monkeypatch, parked):
  gate = boot_update.Gate(require_permission=parked)
  gate.selected = {'selected': True}
  monkeypatch.setattr(boot_update.time, 'monotonic', lambda: .25)
  assert not gate.allowed()
  gate.received = .2
  assert gate.allowed()
  gate.received = 0.
  assert not gate.allowed()


@pytest.mark.skipif(getattr(os, 'geteuid', lambda: -1)() != 0, reason='Requires a root-owned Linux bootstrap fixture')
@pytest.mark.parametrize('fault', [None, 'recovery', 'pending', 'untrusted', 'mismatch', 'root_unit', 'timeout'])
def test_early_display_requires_enrolled_runtime_and_recovers(tmp_path, monkeypatch, fault):
  import install_updates
  import usb_release
  source = tmp_path / 'releases' / ('a' * 40)
  tools = source / 'tools/jetlink'
  tools.mkdir(parents=True)
  (source / 'SOURCE_COMMIT').write_text(source.name)
  (source / '.bundle-sha256').write_text('b' * 64)
  (tmp_path / 'current').symlink_to(source)
  bootstrap = tmp_path / 'updater'
  bootstrap.mkdir()
  for name in ('hud_ar_road.py', 'boot_display.py', 'install_updates.py', 'update_host.py'):
    (tools / name).write_text('example')
  assert 'install_updates.py' in install_updates.bootstrap_files(tools)
  (bootstrap / 'install_updates.py').write_text('example')
  (bootstrap / 'update_host.py').write_text('other' if fault == 'mismatch' else 'example')
  if fault == 'untrusted':
    (source / '.bundle-sha256').chmod(0o666)
  if fault == 'pending':
    (tmp_path / 'updates').mkdir()
    (tmp_path / 'updates/pending.json').touch()
  unit = tmp_path / 'unit'
  unit.write_text('User=root' if fault == 'root_unit' else 'User=jetlink')
  storage = tmp_path / 'storage.json'
  storage.write_text(json.dumps({'state': 'base-recovery' if fault == 'recovery' else 'protected'}))
  paths = {'/etc/systemd/system/carrot-jetlink-boot-display.service': unit, '/run/carrot-storage.json': storage}
  monkeypatch.setattr(update_host, 'Path', lambda value: paths.get(value, Path(value)))
  monkeypatch.setattr(update_host, 'ROOT', tmp_path)
  monkeypatch.setattr(update_host, 'PROTECTED_MARKER', storage)
  monkeypatch.setattr(update_host, '__file__', str(bootstrap / 'update_host.py'))
  monkeypatch.setattr(usb_release, 'sha256_enabled', lambda root: True)
  monkeypatch.setattr(install_updates, '__file__', str(bootstrap / 'install_updates.py'))
  dropin = tmp_path / 'run/runtime.conf'
  monkeypatch.setattr(install_updates, 'BOOT_DISPLAY_DROPIN', dropin)
  calls = []
  def run(command, check, timeout):
    calls.append(command)
    assert check and timeout <= 2
    if fault == 'timeout':
      raise subprocess.TimeoutExpired(command, timeout)
  monkeypatch.setattr(subprocess, 'run', run)
  update_host.early_boot_display()
  if fault is None:
    update_host.early_boot_display()
    assert calls == [['systemctl', 'daemon-reload'],
                     ['systemctl', '--no-block', 'try-restart', 'carrot-jetlink-boot-display']]
    assert source.name in dropin.read_text()
  else:
    assert len(calls) == int(fault == 'timeout')
    assert not dropin.exists()


@pytest.mark.parametrize('code,category,step', [
  (1, 'probe_failed', 'unknown'), (71, 'probe_failed', 'import'), (72, 'probe_failed', 'hud'),
  (73, 'probe_failed', 'model'), (74, 'probe_failed', 'engine'), (75, 'probe_failed', 'inference'),
  (76, 'probe_failed', 'output'), (77, 'probe_failed', 'runtime'), (84, 'probe_timeout', 'engine'),
  (-9, 'probe_killed', 'unknown'), (137, 'probe_killed', 'unknown'),
])
def test_rejected_probe_to_boot_panel(tmp_path, monkeypatch, code, category, step):
  error = subprocess.CalledProcessError(code, ['private-command'], stderr=b'private-text')
  details = update_host.failure_details(error, probing=True)
  monkeypatch.setattr(update_host, 'stage_manifest', lambda *a, **kw: None)
  monkeypatch.setattr(update_host, 'activate', lambda: details)
  monkeypatch.setattr(update_host, 'selected_commit', lambda _: 'new')
  monkeypatch.setattr(update_host, 'ROOT', tmp_path)
  (tmp_path / 'current').mkdir()
  (tmp_path / 'current/SOURCE_COMMIT').write_text('old')
  monkeypatch.setattr(subprocess, 'run', lambda *a, **kw: None)
  gate = boot_update.Gate()
  gate._install({'delivery': 'usb'})
  assert gate.state == 'failed' and not gate.done
  monkeypatch.setattr(boot_status, 'read_json', lambda _: dict(gate.telemetry(), updated=10))
  value = boot_status.update_status(11)
  assert (value['failure_reason'], value['probe_step'], value['probe_exit']) == (category, step, code)
  detail = boot_display.lines({'update': value})[2]
  assert '설치 적용' in detail and f'종료 코드 {code}' in detail
  assert 'private' not in json.dumps(gate.telemetry()) + detail
  gate.report('checking')
  assert 'probe_exit' not in gate.telemetry() and not gate.telemetry()['error']


def test_bad_payload_cannot_interrupt_boot_screen(monkeypatch):
  monkeypatch.setattr(boot_status, 'read_json', lambda _: dict(updated=10, state='failed', failure_stage=[],
                                                             failure_reason={}, probe_step=[], probe_exit=False))
  assert boot_status.update_status(11) == {'state': 'failed', 'fraction': None, 'reason': ''}


@pytest.mark.parametrize('error,category', [(OSError('no space left'), 'storage'), (PermissionError(), 'authentication'),
                                           (ValueError('wrong L4T'), 'runtime'), (ValueError('bundle mismatch'), 'bundle')])
def test_staging_failure_does_not_publish_exception(monkeypatch, error, category):
  def fail(*args, **kwargs):
    raise error
  monkeypatch.setattr(update_host, 'stage_manifest', fail)
  gate = boot_update.Gate()
  gate._install({'delivery': 'usb'})
  assert gate.telemetry()['failure_reason'] == category
  assert gate.telemetry()['error'] == 'Jetson update failed'


def test_initial_boot_progress_retains_fresh_update_fault(monkeypatch):
  monkeypatch.setattr(boot_status.time, 'monotonic', lambda: 100.1)
  values = {str(boot_status.STAGE): {'stage': 'data-check'},
            '/run/carrot-storage.json': {'state': 'base-recovery'},
            '/run/carrot-jetlink-boot-update.json': {'updated': 100., 'state': 'failed',
                                                   'failure_reason': 'storage'}}
  monkeypatch.setattr(boot_status, 'read_json', lambda path: values[str(path)])
  status = boot_status.boot_progress()
  title, rows, detail, error = boot_display.lines(status)
  assert error and title[1] == 'BOOT NEEDS ATTENTION'
  assert rows[0][2] == 'base-recovery' and rows[1][2] == 'data-check'
  assert rows[6][2] == '업데이트 실패 · 이전 버전 보존'
  assert detail == '저장 공간 또는 보호 상태 문제'
