import json
from pathlib import Path
import subprocess
import sys
import pytest

sys.path.insert(0, str(Path(__file__).parent))
import boot_display
import boot_status
import boot_update
import update_host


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