"""Comma update diagnostics on a simulated USB wire, with no devices or network."""
import json
import sys
from types import SimpleNamespace as NS

import pytest

from openpilot.common import jetlink_status as status
from openpilot.common.jetlink_update_failure import FAILURE_REASONS, host_failure
from openpilot.selfdrive.modeld.jetlink import startup
from tools.jetlink import usb_release_client as usb


def test_all_failure_categories_have_display_labels():
  assert set(FAILURE_REASONS) == set(status.FAILURE_REASON_LABELS)


@pytest.mark.parametrize('kind,reason', [(usb.CHECK, 'usb_check'), (usb.BEGIN, 'usb_begin'),
                                         (usb.BEGIN_RESUME, 'usb_begin'), (usb.CHUNK, 'usb_chunk'),
                                         (usb.FINISH, 'usb_finish')])
def test_rejection_is_local_to_request_not_remote_text(kind, reason):
  response = NS(msg_type=usb.ACK, seq=3, payload=b'{"ok":false,"error":"private","failure_reason":"storage"}')
  client = NS(t=NS(send=lambda *a, **k: None, recv=lambda **k: response), _next_seq=lambda: 3)
  with pytest.raises(usb.RegistrationRejected) as caught:
    usb.exchange(client, kind, {}, lambda: True)
  assert caught.value.failure_reason == reason
  assert 'private' not in str(caught.value)


@pytest.mark.parametrize('reply,reason', [(None, 'usb_timeout'), (b'bad', 'usb_ack'), (b'{}', 'usb_ack'),
                                          (b'{"ok":true}', 'usb_incomplete'),
                                          (b'{"ok":false,"error":"private"}', 'usb_finish')])
def test_usb_finish_failure_to_comma_and_web(monkeypatch, reply, reason):
  manifest = {'delivery': 'usb', 'source_commit': 'a' * 40, 'profile': 'test',
              'model': {'size': 10}, 'bundle': {'size': 10}}
  monkeypatch.setattr(startup, 'selected_release', lambda *a, **kw: manifest)
  monkeypatch.setattr(usb, 'validate', lambda _: None)
  monkeypatch.setitem(sys.modules, 'openpilot.common.params', NS(Params=lambda: NS(get_bool=lambda k: k == 'IsOffroad')))
  messages = []
  def receive(**kw):
    if messages[-1] == usb.BEGIN_RESUME:
      return NS(msg_type=usb.ACK, seq=1, payload=b'{"ok":true,"offsets":[10,10]}')
    assert messages[-1] == usb.FINISH
    if reply is None:
      raise TimeoutError('private')
    return NS(msg_type=usb.ACK, seq=2, payload=reply)
  client = NS(t=NS(send=lambda kind, *a, **kw: messages.append(kind), recv=receive),
              _next_seq=lambda: len(messages) + 1)
  peer = {'carrot_host': 'jetson', startup.CAPABILITY: True, 'carrot_usb_sha256_v1': True,
          'carrot_usb_sha256_resume_v1': True}
  reports = []
  with pytest.raises((ValueError, TimeoutError)):
    startup.wait_for_boot_update(client, peer, None, lambda: True, lambda *a, **kw: reports.append(kw['host_update']))
  assert messages == [usb.BEGIN_RESUME, usb.FINISH]
  assert reports[-1] == {'state': 'failed', 'failure_stage': 'verifying', 'failure_reason': reason, 'failure_package': 'main'}
  link = {'state': 'updating', 'peer': peer, 'host_update': reports[-1], 'updated': status.time.monotonic()}
  health = status.diagnostics((link, {}))
  assert health['update_failure']['failure_reason'] == reason and '주행 패키지' in health['reason']
  assert 'private' not in json.dumps(health) and 'USB' in status.badge((link, {}))[0]


@pytest.mark.parametrize('message,reason', [
  ('Selected release verification failed', 'selection'),
  ('Installed L4T does not match the release', 'runtime'),
  ('Local experiment asset is missing or corrupt: model.onnx', 'model_hash'),
  ('Local experiment asset is missing or corrupt: host.tar.gz', 'bundle_hash'),
  ('[Errno 28] No space left on device: private', 'storage'),
  ('Unknown private string', 'host_verify'),
  (['malformed'], 'host_verify'),
])
def test_legacy_receiver_categories(message, reason):
  value = host_failure({'failure_stage': 'verifying', 'error': message, 'failure_package': 'lane',
                        'failure_reason': 'usb_finish', 'probe_exit': False})
  assert value == {'state': 'failed', 'failure_stage': 'verifying', 'failure_reason': reason}


def test_reported_probe_survives_disconnect_and_retry(monkeypatch):
  monkeypatch.setattr(startup, 'selected_release', lambda *a, **kw: {})
  failure = {'state': 'failed', 'failure_stage': 'installing', 'failure_reason': 'probe_timeout',
             'probe_step': 'engine', 'probe_exit': 84}
  reports = []
  def receive():
    if reports:
      raise ConnectionError('disconnected')
    return {'carrot_update': dict(failure, error='private', unexpected='private')}
  client = NS(t=NS(send_json=lambda *a: None), _next_seq=lambda: 1, state=receive)
  peer = {'carrot_host': 'jetson', startup.CAPABILITY: True}
  with pytest.raises(ConnectionError):
    startup.wait_for_boot_update(client, peer, None, lambda: True, lambda *a, **kw: reports.append(kw['host_update']),
                                 sleep=lambda _: None)
  assert reports == [failure]
  now = [21.]
  monkeypatch.setattr(status.time, 'monotonic', lambda: now[0])
  link = {'state': 'updating', 'peer': peer, 'host_update_failure': dict(failure, updated=20.),
          'host_update': {'state': 'transferring', 'fraction': .4}, 'updated': now[0]}
  text = status.diagnostics((link, {}))['reason']
  assert '40% · 직전 실패: 설치' in text and text.count('엔진') == text.count('84') == 1
  now[0] = link['updated'] = 55.
  assert '직전' not in status.diagnostics((link, {}))['reason']


@pytest.mark.parametrize('reason,stage', [('cache', 'checking_files'), ('download_hash', 'downloading'),
                                          ('download_http', 'downloading')])
def test_local_asset_failures_before_first_progress(reason, stage):
  value = startup._local_failure(usb.UpdateError('private', reason), 'checking_usb', 'main')
  assert value == {'state': 'failed', 'failure_stage': stage, 'failure_reason': reason, 'failure_package': 'main'}
