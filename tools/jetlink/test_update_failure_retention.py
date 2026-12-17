import json
import sys
from types import SimpleNamespace

from openpilot.common.jetlink_update_failure import failure_fields
from openpilot.selfdrive.modeld.jetlink import daemon


def test_failure_fields_allowlists_codes_and_rejects_raw_values():
  value = {
    'failure_stage': 'transferring', 'failure_reason': 'probe_timeout',
    'probe_step': 'engine', 'probe_exit': -124, 'failure_package': 'main',
    'state': 'failed', 'updated': 123., 'error': 'private token: secret',
    'failure_stage_extra': 'private', 'failure_package_extra': 'private',
  }
  assert failure_fields(value) == {
    'failure_stage': 'transferring', 'failure_reason': 'probe_timeout',
    'probe_step': 'engine', 'probe_exit': -124, 'failure_package': 'main',
  }
  assert failure_fields({'failure_stage': ['private'], 'failure_reason': 'raw-secret',
                         'probe_step': 'private', 'probe_exit': True,
                         'failure_package': 'private-package', 'error': 'do not retain'}) == {}
  assert failure_fields(None) == {}


def test_failed_update_details_are_retained_and_cloudlog_is_sanitized_and_deduplicated(tmp_path, monkeypatch):
  events = []
  monkeypatch.setitem(sys.modules, 'openpilot.common.swaglog',
                      SimpleNamespace(cloudlog=SimpleNamespace(event=lambda name, **fields: events.append((name, fields)))))
  monkeypatch.setattr(daemon, 'STATUS', tmp_path / 'status.json')
  monkeypatch.setattr(daemon, 'LAST_STATUS_EVENT', None)
  monkeypatch.setattr(daemon, 'LAST_UPDATE_FAILURE', None)
  monkeypatch.setattr(daemon.time, 'monotonic', lambda: 10.)
  peer = {'carrot_host': 'jetson'}
  failure = {'state': 'failed', 'failure_stage': 'verifying', 'failure_reason': 'probe_timeout',
             'probe_step': 'engine', 'probe_exit': -124, 'failure_package': 'main',
             'error': 'private URL https://secret.invalid/key'}

  daemon.publish('updating', peer=peer, host_update=failure, error='secret')
  daemon.publish('updating', peer=peer, host_update=dict(failure, updated=11.))
  record = json.loads(daemon.STATUS.read_text())
  assert record['host_update_failure'] == {
    'updated': 10., 'state': 'failed', 'failure_stage': 'verifying', 'failure_reason': 'probe_timeout',
    'probe_step': 'engine', 'probe_exit': -124, 'failure_package': 'main',
  }
  assert record['host_update'] == {
    'state': 'failed', 'failure_stage': 'verifying', 'failure_reason': 'probe_timeout',
    'probe_step': 'engine', 'probe_exit': -124, 'failure_package': 'main',
  }
  assert 'secret' not in json.dumps(record)
  assert len(events) == 1
  name, event = events[0]
  assert name == 'jetlinkConnectionState'
  assert {key: event[key] for key in ('update_failure_state', 'failure_stage', 'failure_reason',
                                      'probe_step', 'probe_exit', 'failure_package')} == {
    'update_failure_state': 'failed', 'failure_stage': 'verifying', 'failure_reason': 'probe_timeout',
    'probe_step': 'engine', 'probe_exit': -124, 'failure_package': 'main',
  }
  assert 'error' not in event and 'secret' not in repr(event)

  daemon.publish('retrying', peer=peer)
  assert json.loads(daemon.STATUS.read_text())['host_update_failure']['failure_reason'] == 'probe_timeout'
  daemon.publish('updating', peer=peer, host_update={'state': 'receiver_required', 'error': 'secret'})
  retained = json.loads(daemon.STATUS.read_text())['host_update_failure']
  assert retained['state'] == 'receiver_required' and 'error' not in retained
  assert json.loads(daemon.STATUS.read_text())['host_update'] == {'state': 'receiver_required'}
  daemon.publish('updating', peer=peer, host_update={'state': 'ready'})
  assert 'host_update_failure' not in json.loads(daemon.STATUS.read_text())
