from types import SimpleNamespace
from pathlib import Path
import sys

import pytest

from openpilot.selfdrive.modeld.jetlink import daemon, link
from openpilot.selfdrive.modeld.jetlink.compat import ProtocolChoice
from jetlink.transport.base import LinkTimeout


def test_parked_lease_reader_only_polls_eligible_pv5_at_two_hz(monkeypatch):
  from openpilot import cereal
  from openpilot.cereal import car
  from openpilot.common import pv5_parked_dashcam as dashcam
  now = [10_000_000_000]
  polls = []
  settings = {'CarParams': car.CarParams.new_message(brand='hyundai', carFingerprint='other').to_bytes(),
              dashcam.PARAM: True, dashcam.TELEMETRY_ONLY_PARAM: True}

  class ManagerSource(dict):
    logMonoTime = {'managerState': now[0]}
    valid = {'managerState': True}

    def update(self, timeout):
      assert timeout == 0
      polls.append(now[0])

  source = ManagerSource(managerState=SimpleNamespace(pv5ParkTelemetryOnly=True))
  monkeypatch.setitem(sys.modules, 'openpilot.common.params', SimpleNamespace(
    Params=lambda: SimpleNamespace(get=settings.get, get_bool=lambda key: settings.get(key) is True)))
  monkeypatch.setattr(dashcam, 'supported', lambda *args: True)
  messaging = SimpleNamespace(SubMaster=lambda services: source)
  monkeypatch.setattr(cereal, 'messaging', messaging, raising=False)
  monkeypatch.setitem(sys.modules, 'openpilot.cereal.messaging', messaging)
  monkeypatch.setattr(daemon.time, 'monotonic_ns', lambda: now[0])
  requested = daemon.parked_telemetry_reader()
  assert not requested() and not polls

  settings['CarParams'] = car.CarParams.new_message(brand='hyundai', carFingerprint='KIA_PV5').to_bytes()
  now[0] += 1_000_000_000
  source.logMonoTime['managerState'] = now[0]
  for _ in range(100):
    assert requested()
  assert polls == [now[0]]
  now[0] += 500_000_000
  assert requested() and len(polls) == 2

  settings[dashcam.TELEMETRY_ONLY_PARAM] = False
  now[0] += 500_000_000
  assert not requested() and len(polls) == 2


@pytest.mark.parametrize('failure', ['get_bool', 'CarParams', 'malformed'])
def test_parked_lease_reader_unavailable_settings_allow_normal_inference(monkeypatch, failure):
  from openpilot.common import pv5_parked_dashcam as dashcam
  def get(key):
    if key == 'CarParams':
      if failure == 'CarParams':
        raise OSError('cannot read CarParams')
      return b'not a CarParams packet'
    return True

  def get_bool(key):
    if failure == 'get_bool':
      raise OSError('cannot read opt-in')
    return True

  monkeypatch.setattr(dashcam, 'supported', lambda: True)
  monkeypatch.setitem(sys.modules, 'openpilot.common.params', SimpleNamespace(
    Params=lambda: SimpleNamespace(get=get, get_bool=get_bool)))
  assert not daemon.parked_telemetry_reader()()


def test_parked_display_sends_without_engine_or_media_and_exits_on_wake(monkeypatch):
  calls = []
  peer = {'carrot_host': 'jetson', daemon.HUD_USB_CAPABILITY: True}
  client = SimpleNamespace(state=lambda: {'carrot_hud_connected': True})
  publisher = SimpleNamespace(close=lambda: calls.append('closed'))
  params = SimpleNamespace(put_bool_nonblocking=lambda *args: calls.append(args))
  awake = iter((True, True, False))
  monkeypatch.setattr(daemon, 'host_attached', lambda: True)
  monkeypatch.setattr(daemon, 'display_publisher', lambda *args: publisher)
  monkeypatch.setattr(daemon, 'publish', lambda state, **fields: calls.append(state))
  monkeypatch.setattr(daemon, 'publish_hud', lambda *args, include_media, parked_only: calls.append((include_media, parked_only)))
  monkeypatch.setattr(daemon.time, 'sleep', lambda delay: None)
  daemon.serve_parked_display(client, peer, lambda: next(awake), params)
  assert calls == [('ClusterHudConnected', True), 'parked', (False, True), (False, True), 'closed']


def test_warm_usb_session_keeps_hud_and_defers_local_model_connections(monkeypatch):
  from openpilot.selfdrive.modeld.jetlink import park_update
  from tools.jetlink import model_library
  calls = []
  peer = {'carrot_host': 'jetson', daemon.HUD_USB_CAPABILITY: True, daemon.NAVI_CAPABILITY: True}
  client = SimpleNamespace(spec=link.SPEC, last_state=None, state=lambda: {'loaded': link.SPEC.sha256})
  monkeypatch.setitem(sys.modules, 'openpilot.common.params', SimpleNamespace(Params=SimpleNamespace))
  monkeypatch.setitem(sys.modules, 'openpilot.common.swaglog', SimpleNamespace(cloudlog=SimpleNamespace(event=object())))
  monkeypatch.setattr(park_update, 'Watcher', lambda *a, **kw: SimpleNamespace(tick=lambda _: calls.append('update')))
  monkeypatch.setattr(model_library, 'Client', lambda *a: SimpleNamespace(idle=lambda *a: calls.append('library')))
  monkeypatch.setattr(daemon, 'update_affinity', lambda: None)
  monkeypatch.setattr(daemon, 'publish', lambda state, **fields: calls.append(state))
  monkeypatch.setattr(daemon, 'check_loaded', lambda *a: calls.append('check loaded'))
  monkeypatch.setattr(daemon, 'publish_idle_hud', lambda *a, navigation, **kw: calls.append(('hud', navigation)))
  monkeypatch.setattr(daemon, 'publish_hud', lambda *a, include_media, parked_only: calls.append(('parked hud', include_media, parked_only)))
  monkeypatch.setattr(daemon.time, 'monotonic', lambda: 20.)

  class EarlyModelSocket:
    def __enter__(self):
      return self

    def __exit__(self, *args):
      calls.append('refused local')

  parked = iter((False, True, True, False))
  attached = iter((True, True, True, True, False))
  attempts = iter((None, EarlyModelSocket(), None, None))
  def accept():
    connection = next(attempts)
    if connection is None:
      raise TimeoutError
    return connection, None

  monkeypatch.setattr(daemon, 'host_attached', lambda: next(attached))
  daemon._serve_local(SimpleNamespace(accept=accept), client, peer, SimpleNamespace(), None,
                      parked_telemetry=lambda: next(parked), set_parked=lambda active: calls.append(('state', active)))
  assert calls == [('state', False), 'update', 'ready', 'library', ('hud', True),
                   ('state', True), 'parked', 'refused local', ('parked hud', False, True),
                   ('state', False), 'check loaded', 'update', 'ready', 'library', ('hud', True)]


def test_parked_display_rejects_last_road_packet_and_keeps_can_snapshot():
  frames = []
  client = SimpleNamespace(t=SimpleNamespace(send=lambda kind, seq, data: frames.append(data[0])), _next_seq=lambda: 1)
  publisher = SimpleNamespace(park_telemetry_only=False, packet=lambda: b'road')
  daemon.publish_hud(client, publisher, include_media=False, parked_only=True)
  assert frames == []
  publisher.park_telemetry_only, publisher.packet = True, lambda: b'can'
  daemon.publish_hud(client, publisher, include_media=False, parked_only=True)
  assert frames == [b'can']


@pytest.mark.parametrize('state,level', [('loading', 20), ('connecting', 20), ('ready', 20), ('retrying', 40), ('blocked', 40)])
def test_connection_event_records_deferral_identity_and_real_severity(tmp_path, monkeypatch, state, level):
  from logging.handlers import BufferingHandler
  from openpilot.common.logging_extra import SwagLogger
  logger = SwagLogger()
  records = BufferingHandler(20)
  logger.addHandler(records)
  # Exercise the real event severity without starting the device's ZMQ sink.
  monkeypatch.setitem(sys.modules, 'openpilot.common.swaglog', SimpleNamespace(cloudlog=logger))
  monkeypatch.setattr(daemon, 'STATUS', tmp_path / 'status.json')
  monkeypatch.setattr(daemon, 'LAST_STATUS_EVENT', None)
  peer = {'carrot_host': 'jetson', 'carrot_source_commit': 'a' * 40, 'loaded': 'b' * 64}
  preparation = {'stage': 'waiting', 'message': 'Jetlink model setup requires ignition off'}
  for _ in range(2):
    daemon.publish(state, peer=peer, preparation=preparation, error='')
  assert len(records.buffer) == 1
  record = records.buffer[0]
  assert record.levelno == level
  assert record.msg['message'] == preparation['message']
  assert record.msg['loaded_sha256'] == peer['loaded']
  assert record.msg['requested_sha256'] == daemon.JETSON_SPEC.sha256
  assert record.msg['source_commit'] == peer['carrot_source_commit']
  preparation['message'] = 'Jetson disconnected'
  daemon.publish(state, peer=peer, preparation=preparation)
  assert len(records.buffer) == 2


def test_greet_only_changes_protocol_for_next_connection_after_failure():
  choice = ProtocolChoice('auto')
  transport = SimpleNamespace(protocol_version=choice.version)
  def hello():
    raise LinkTimeout('only 0 of 32 bytes arrived in time')
  with pytest.raises(LinkTimeout):
    daemon.greet(SimpleNamespace(hello=hello), choice)
  assert choice.version == 2
  assert transport.protocol_version == 3
  peer = {'protocol': 2}
  assert daemon.greet(SimpleNamespace(hello=lambda: peer), choice) == peer
  assert choice.version == 2


def test_update_failure_record_persists_through_retry_and_clears_on_ready(tmp_path, monkeypatch):
  import json
  from openpilot.common import jetlink_status

  monkeypatch.setitem(sys.modules, 'openpilot.common.swaglog',
                      SimpleNamespace(cloudlog=SimpleNamespace(event=lambda *a, **kw: None)))
  monkeypatch.setattr(daemon, 'STATUS', tmp_path / 'status.json')
  monkeypatch.setattr(daemon, 'LAST_STATUS_EVENT', None)
  monkeypatch.setattr(daemon, 'LAST_UPDATE_FAILURE', None)
  monkeypatch.setattr(daemon.time, 'monotonic', lambda: 10.)
  peer = {'carrot_host': 'jetson'}
  daemon.publish('updating', peer=peer, host_update={'state': 'failed', 'failure_stage': 'transferring'})
  daemon.publish('retrying', peer=peer)
  daemon.publish('connecting', peer=None)
  snapshot = (json.loads(daemon.STATUS.read_text()), {})
  assert 'USB 전송 실패' in jetlink_status.diagnostics(snapshot)['reason']
  daemon.publish('updating', peer=peer, host_update={'state': 'transferring', 'fraction': .4})
  snapshot = (json.loads(daemon.STATUS.read_text()), {})
  assert '40% · 직전 실패: USB 전송' in jetlink_status.diagnostics(snapshot)['reason']
  daemon.publish('updating', peer=peer, host_update={'state': 'ready'})
  assert 'host_update_failure' not in json.loads(daemon.STATUS.read_text())


@pytest.mark.parametrize('mode', ['usb', 'ios', 'android'])
@pytest.mark.parametrize('speed', ['super-speed', 'super-speed-plus'])
def test_all_modes_accept_usb3(mode, speed):
  daemon.validate_speed(speed, mode)


def test_usb2_is_explicit_phone_only_without_deadline_change():
  for mode in ('ios', 'android'):
    daemon.validate_speed('high-speed', mode)
  with pytest.raises(RuntimeError, match='USB speed'):
    daemon.validate_speed('high-speed', 'usb')


@pytest.mark.parametrize('speed', ['full-speed', 'low-speed', 'UNKNOWN', ''])
@pytest.mark.parametrize('mode', ['usb', 'ios', 'android'])
def test_unusable_speed_is_rejected(mode, speed):
  with pytest.raises(RuntimeError, match='USB speed'):
    daemon.validate_speed(speed, mode)


@pytest.mark.parametrize('mode', ['ios', 'android'])
def test_phone_checks_data_role_not_power_role(tmp_path, monkeypatch, mode):
  role = tmp_path / 'current_dr'
  monkeypatch.setattr(daemon, 'DATA_ROLE', role)
  monkeypatch.setattr(daemon, 'TRANSPORT_MODE', mode)
  role.write_text('ufp\n')
  assert daemon.host_attached()
  role.write_text('dfp\n')
  assert not daemon.host_attached()
  role.unlink()
  assert not daemon.host_attached()


@pytest.mark.parametrize('mode,scenario', [
  ('usb', 'stop'), ('android', 'stop'), ('ios', 'stop'), ('auto', 'stop'),
  ('ios', 'retry'), ('auto', 'retry'), ('ios', 'detach'), ('auto', 'detach'),
  ('ios', 'unsafe'), ('auto', 'unsafe'),
  ('auto', 'constructor-unsafe'),
  ('auto', 'usb-success'), ('auto', 'usb-fail'), ('auto', 'ncm-unavailable'),
  ('auto', 'usb-v2'), ('auto', 'usb-exhausted'), ('auto', 'usb-pinned'),
  ('auto', 'usb-unsafe'), ('auto', 'brief-detach'),
  ('auto', 'usb-late'), ('auto', 'ncm-cleanup-unsafe'),
  ('auto', 'power-fail'), ('usb', 'power-fail'),
  ('usb', 'resident-update'), ('usb', 'resident-update-detach'),
  ('usb', 'matched-gate'), ('usb', 'different-gate'),
])
def test_daemon_wires_mode_protocol_and_separate_ios_owner(tmp_path, monkeypatch, mode, scenario):
  calls = []
  gate_drop = scenario in ('matched-gate', 'different-gate')
  if gate_drop:
    from openpilot.selfdrive.modeld.jetlink import startup
    manifest = {'source_commit': 'c' * 40, 'delivery': 'usb', 'integrity': 'sha256', 'profile': 'jetson-pv5-hud-n16'}
    monkeypatch.setattr(startup, 'selected_release', lambda *a, **kw: manifest)
    monkeypatch.setattr(daemon, 'WifiPublisher', lambda: SimpleNamespace(
      send=lambda client, initial: calls.append(('wifi', initial)), close=lambda: calls.append('wifi.close')))
    def lose_transport(*args):
      calls.append('check')
      raise LinkTimeout('lost transport during boot')
    monkeypatch.setattr(daemon, 'wait_for_boot_update', lose_transport)
  power_steps = []
  monkeypatch.setattr(daemon, 'UsbInputPower', lambda: SimpleNamespace(
    step=lambda: power_steps.append(len(calls)), protected=scenario != 'power-fail', error='USB input cut failed'))
  attached = [True]
  reports = []
  udcs = tmp_path / 'udc'
  (udcs / 'controller').mkdir(parents=True)
  (udcs / 'controller' / 'current_speed').write_text('super-speed\n')
  def path(value):
    if value == '/sys/class/udc':
      return udcs
    if value == daemon.SOCKET:
      return tmp_path / 'local.sock'
    return Path(value)
  monkeypatch.setattr(daemon, 'Path', path)
  monkeypatch.setattr(daemon, 'open', lambda *a: (tmp_path / 'owner.lock').open('w'), raising=False)
  monkeypatch.setattr(daemon.fcntl, 'flock', lambda *a: None)
  monkeypatch.setattr(daemon, 'transport_mode', lambda: mode)
  monkeypatch.setenv('JETLINK_PROTOCOL', '3' if scenario == 'usb-pinned' else 'auto')
  if gate_drop:
    monkeypatch.setenv('JETLINK_PROTOCOL', '2')
  monkeypatch.setattr(daemon, 'TRANSPORT_MODE', 'usb')
  monkeypatch.setattr(daemon, 'update_affinity', lambda: None)
  monkeypatch.setattr(daemon, 'host_attached', lambda: attached[0])
  monkeypatch.setattr(daemon, '_role_attached', lambda: attached[0])
  monkeypatch.setattr(daemon, 'publish', lambda state, **kw: reports.append((state, kw)))
  def sleep(delay):
    if gate_drop:
      calls.append(('retry', delay))
      raise KeyboardInterrupt
    assert scenario != 'stop', 'must not rebind while waiting for the phone dial'
    if reports[-1][0] == 'blocked':
      raise KeyboardInterrupt
    if delay == 1:
      assert reports[-1][0] == 'waiting'
      attached[0] = True
    else:
      assert delay == (0.25 if mode == 'usb' and scenario in ('resident-update', 'resident-update-detach') else 2)
  monkeypatch.setattr(daemon.time, 'sleep', sleep)
  monkeypatch.setattr(daemon, 'gc', SimpleNamespace(disable=lambda: None, freeze=lambda: None, collect=lambda: None))
  monkeypatch.setattr(daemon.os, 'sched_setscheduler', lambda *a: None)
  monkeypatch.setattr(daemon.os, 'sched_setaffinity', lambda *a: None)
  listener = SimpleNamespace(bind=lambda *a: None, listen=lambda *a: None, settimeout=lambda *a: None,
                             close=lambda: calls.append('listener.close'))
  monkeypatch.setattr(daemon.socket, 'socket', lambda *a: listener)
  monkeypatch.setattr(daemon.os, 'chmod', lambda *a: None)
  monkeypatch.setattr(daemon, 'setup_gadget', lambda value: calls.append(('setup', value)))
  owner = SimpleNamespace(close=lambda: calls.append('owner.close'), bound_udc='controller', _configured=lambda: True)
  if scenario in ('usb-success', 'usb-fail', 'usb-v2', 'usb-exhausted', 'usb-pinned', 'usb-unsafe', 'usb-late'):
    monkeypatch.setattr(daemon.AutoTransport, 'GRACE', 0.)
  if scenario == 'usb-late':
    monkeypatch.setattr(daemon.AutoTransport, 'RETRY_GRACE', 0.)
  phone = SimpleNamespace()
  def make_owner(*a, **kw):
    if scenario == 'constructor-unsafe':
      raise daemon.UnsafeCleanupError('constructor could not release controller')
    return owner
  monkeypatch.setattr(daemon, 'CarrotTransport', make_owner)
  class Cable:
    def __init__(self, value):
      assert value is owner
      self.accepts = 0
      self.listener = object()
    def start(self):
      calls.append('cable.start')
      if scenario in ('ncm-unavailable', 'ncm-cleanup-unsafe'):
        self.listener = None
        raise daemon.MobileLinkError('NCM kernel support unavailable')
    def accept(self, timeout):
      assert timeout == 1.
      calls.append('cable.accept')
      self.accepts += 1
      if scenario == 'usb-late':
        raise LinkTimeout('USB server has not finished booting')
      if ((self.accepts == 1 and not (scenario == 'usb-fail' and calls.count('hello') == 1)) or
          (scenario in ('usb-v2', 'usb-exhausted') and calls.count('hello') < 2)):
        raise LinkTimeout('phone not dialed yet')
      return phone
    def close(self):
      calls.append('cable.close')
      if scenario == 'ncm-cleanup-unsafe':
        raise RuntimeError('owned network cleanup failed')
  monkeypatch.setattr(daemon, 'MobileCable', Cable)
  class Client:
    last_state = None
    spec = link.SPEC
    def __init__(self, transport, **kw):
      expected = owner if (scenario in ('usb-success', 'usb-late', 'ncm-unavailable') or
                          (scenario in ('usb-fail', 'usb-pinned', 'usb-unsafe') and calls.count('hello') == 0) or
                          (scenario in ('usb-v2', 'usb-exhausted') and calls.count('hello') < 2)) else (
        phone if mode in ('auto', 'ios') else owner)
      assert transport is expected
      assert transport.protocol_version == (2 if gate_drop or transport is owner and calls.count('hello') == 1
                                            and not scenario.startswith('resident-update') else 3)
      self.t = transport
    def hello(self, timeout=None):
      calls.append('hello')
      if gate_drop:
        return {'protocol': 2, 'carrot_host': 'jetson', daemon.BOOT_UPDATE_CAPABILITY: True,
                daemon.WIFI_CAPABILITY: True, 'carrot_usb_sha256_check_v1': True,
                'usb_source_commit': ('c' if scenario == 'matched-gate' else 'd') * 40}
      if scenario.startswith('resident-update'):
        from openpilot.selfdrive.modeld.jetlink.contracts import JETSON_SPEC
        return {'protocol': 3, 'backend': 'trt', 'device': 'orin', 'carrot_host': 'jetson', 'loaded': JETSON_SPEC.sha256}
      if self.t is owner and mode == 'auto':
        assert timeout == (None if scenario == 'ncm-unavailable' else 3.)
        if (scenario in ('usb-fail', 'usb-pinned', 'usb-exhausted', 'usb-unsafe') or
            (scenario == 'usb-v2' and calls.count('hello') == 1) or
            (scenario == 'usb-late' and calls.count('hello') <= 2)):
          raise LinkTimeout('bounded discovery write failed')
        if scenario == 'usb-v2':
          return {'protocol': 2, 'backend': 'trt', 'device': 'orin', 'carrot_host': 'jetson'}
        return {'protocol': 3, 'backend': 'ort', 'device': 'ane-Apple_M4', 'loaded': link.SPEC.sha256}
      return {'protocol': 3, 'backend': 'ort', 'device': 'ane-Apple_A17_Pro', 'loaded': link.SPEC.sha256} if mode == 'auto' else {'protocol': 3}
    def infer(self, images, packed, frame, reset):
      assert reset and packed.size == link.SPEC.packed_nelem
    def close(self):
      calls.append('client.close')
      if scenario in ('unsafe', 'usb-unsafe'):
        raise RuntimeError('session cleanup ownership unsafe')
      if self.t is owner:
        owner.close()
  monkeypatch.setattr(daemon, 'JetlinkClient', Client)
  monkeypatch.setitem(sys.modules, 'openpilot.common.params', SimpleNamespace(
    Params=lambda: SimpleNamespace(get_bool=lambda key: key == 'IsOffroad')))
  resident_guards = []
  if scenario.startswith('resident-update'):
    from openpilot.selfdrive.modeld.jetlink import park_update, startup
    def reconcile(*a, **kw):
      assert 'prepare' not in calls
      resident_guards.append(kw['resident_retry'])
      if 'handoff' not in calls:
        calls.append('handoff')
        if scenario == 'resident-update-detach':
          attached[0] = False
        raise startup.RuntimeHandoff('Resident old Jetson accepted the update gate', stage='park-handoff-requested')
    monkeypatch.setattr(park_update, 'wait_for_running_update', reconcile)
  def prepare(client, peer, offroad, connected, progress, **kw):
    expected = 'usb' if scenario in ('usb-success', 'usb-v2', 'usb-late', 'ncm-unavailable') else ('ios' if mode == 'auto' else mode)
    assert kw['mode'] == expected and offroad() and connected()
    if scenario.startswith('resident-update'):
      if calls.count('hello') != 2 or 'handoff' not in calls:
        pytest.fail('Engine preparation reached before resident-runtime update handoff')
    calls.append('prepare')
  monkeypatch.setattr(daemon, 'prepare', prepare)
  def serve(*a, **kwargs):
    calls.append('serve')
    if scenario.startswith('resident-update'):
      if len(resident_guards) != 2 or kwargs['resident_retry'] is not resident_guards[1]:
        pytest.fail('Connected Jetson must reuse the latest resident retry guard')
      if (resident_guards[0] is resident_guards[1]) != (scenario == 'resident-update'):
        pytest.fail('Only a physical detach should replace the resident retry guard')
    if scenario in ('retry', 'detach', 'unsafe', 'brief-detach') and calls.count('serve') == 1:
      if scenario == 'detach':
        attached[0] = False
      if scenario == 'brief-detach':
        daemon.SESSION_DETACHED = True
      raise LinkTimeout('session ended')
    raise KeyboardInterrupt
  monkeypatch.setattr(daemon, 'serve_local', serve)
  with pytest.raises(KeyboardInterrupt):
    daemon.main()
  assert power_steps and power_steps[0] == 0  # Before gadget setup in every configured mode.
  if scenario == 'power-fail':
    assert calls == ['listener.close']  # Only local IPC cleanup, no USB operations.
    assert ('blocked', {'peer': None, 'error': 'USB input cut failed'}) in reports
    return
  assert calls[0] == ('setup', mode)
  if gate_drop:
    assert ('wifi', scenario == 'different-gate') in calls
    delay = .25 if scenario == 'matched-gate' else 2
    assert calls.index('check') < calls.index('owner.close') < calls.index(('retry', delay))
    assert 'prepare' not in calls and 'serve' not in calls
    return
  if scenario == 'constructor-unsafe':
    assert calls.count(('setup', mode)) == 1
    assert 'hello' not in calls and 'owner.close' not in calls
    assert reports[-2][0] == 'blocked'
    return
  if scenario == 'ncm-unavailable':
    assert calls.count(('setup', 'auto')) == calls.count(('setup', 'usb')) == 1
    assert calls.count('hello') == calls.count('serve') == 1
    assert calls.index('cable.close') < calls.index(('setup', 'usb'))
    assert any('retrying bulk USB' in report.get('error', '') for _, report in reports)
    assert not any(state == 'blocked' for state, _ in reports)
    return
  if scenario == 'ncm-cleanup-unsafe':
    assert calls.count(('setup', 'auto')) == 1 and ('setup', 'usb') not in calls
    assert reports[-2][0] == 'blocked' and 'hello' not in calls
    return
  if scenario == 'usb-late':
    assert calls.count('hello') == 3 and calls.count('serve') == 1
    assert calls.count(('setup', 'auto')) == 3
    assert not any(state == 'waiting' for state, _ in reports)  # no unplug
    return
  if scenario == 'usb-unsafe':
    assert calls.count(('setup', 'auto')) == 1
    assert calls.count('hello') == 1 and 'serve' not in calls
    assert reports[-2][0] == 'blocked'
    return
  if scenario in ('usb-success', 'usb-fail', 'usb-v2', 'usb-exhausted', 'usb-pinned'):
    hello, starts, accepts, closes = {
      'usb-success': (1, 1, 1, 2), 'usb-fail': (2, 2, 2, 3), 'usb-pinned': (2, 2, 3, 3),
      'usb-v2': (2, 2, 2, 4), 'usb-exhausted': (3, 3, 4, 5),
    }[scenario]
    assert calls.count('hello') == hello
    assert calls.count('cable.start') == starts
    assert calls.count('cable.accept') == accepts
    assert calls.count('owner.close') == closes
    assert calls.count(('setup', 'auto')) == starts
    assert 'teardown' not in calls
    return
  assert calls.count('owner.close') == (2 if scenario in ('detach', 'brief-detach', 'resident-update', 'resident-update-detach') else 1)
  if scenario.startswith('resident-update'):
    assert any(report.get('preparation') == {'stage': 'park-handoff-requested'} for _, report in reports)
  assert calls.index('hello') < calls.index('prepare')
  if mode in ('auto', 'ios'):
    assert calls.count('cable.accept') == {'stop': 2, 'retry': 3, 'detach': 4, 'brief-detach': 4, 'unsafe': 2}[scenario]
    assert calls.index('cable.start') < calls.index('cable.accept') < calls.index('hello')
    assert calls.index('client.close') < calls.index('cable.close') < calls.index('owner.close')
    assert 'teardown' not in calls
    assert calls.count('cable.start') == (2 if scenario in ('detach', 'brief-detach') else 1)
    assert calls.count('hello') == (2 if scenario in ('detach', 'brief-detach', 'retry') else 1)
    if scenario in ('detach', 'brief-detach'):
      waiting = [report for state, report in reports if state == 'waiting']
      assert len(waiting) == 1 and waiting[0]['peer'] is None
    if scenario == 'unsafe':
      blocked = [report for state, report in reports if state == 'blocked']
      assert len(blocked) == 1 and 'Unsafe Jetlink cleanup' in blocked[0]['error']
  else:
    assert 'cable.start' not in calls and 'teardown' not in calls


def test_parallax_usb_prefers_compatible_boot_protocol(monkeypatch):
  from jetlink.parallax_wire import MODEL_SHA
  monkeypatch.delenv('JETLINK_PROTOCOL', raising=False)
  monkeypatch.setattr(daemon, 'JETSON_SPEC', SimpleNamespace(sha256=MODEL_SHA))
  choice = daemon.initial_protocol('usb')
  assert choice.automatic and choice.version == 2
  choice.handshake_failed()
  assert choice.version == 3
  for mode in ('auto', 'ios', 'android'):
    assert daemon.initial_protocol(mode).version == 3
  monkeypatch.setenv('JETLINK_PROTOCOL', '3')
  assert daemon.initial_protocol('usb').version == 3
  monkeypatch.delenv('JETLINK_PROTOCOL')
  monkeypatch.setattr(daemon, 'JETSON_SPEC', SimpleNamespace(sha256='other'))
  assert daemon.initial_protocol('usb').version == 3


@pytest.mark.parametrize('mode', ['usb', 'auto'])
def test_pv5_usb_starts_at_v2_then_preserves_hello_fallback(monkeypatch, mode):
  from openpilot.common import big_model_catalog
  from openpilot.selfdrive.modeld.jetlink import startup
  monkeypatch.delenv('JETLINK_PROTOCOL', raising=False)
  monkeypatch.setattr(daemon, 'JETSON_SPEC', SimpleNamespace(sha256='other'))
  monkeypatch.setattr(big_model_catalog, 'last_vehicle_is_pv5', lambda: True)
  manifest = {'source_commit': 'c' * 40, 'delivery': 'usb', 'integrity': 'sha256', 'profile': 'jetson-pv5-hud-n16'}
  monkeypatch.setattr(startup, 'selected_release', lambda *a, **kw: manifest)
  choice = daemon.initial_protocol(mode)
  assert choice.automatic and choice.version == 2

  def failed_hello():
    raise LinkTimeout('strict v3 peer did not accept v2')

  with pytest.raises(LinkTimeout):
    daemon.greet(SimpleNamespace(hello=failed_hello), choice)
  assert choice.version == 3
  fresh = SimpleNamespace(hello=lambda: {'protocol': 3})
  assert daemon.greet(fresh, choice) == {'protocol': 3}
  assert daemon.initial_protocol(mode).version == 2  # New physical attachment.
  assert daemon.initial_protocol('ios').version == 3
  assert daemon.initial_protocol('android').version == 3

  monkeypatch.setenv('JETLINK_PROTOCOL', '3')
  assert daemon.initial_protocol(mode).version == 3
  monkeypatch.delenv('JETLINK_PROTOCOL')
  manifest['delivery'] = 'local'
  assert daemon.initial_protocol(mode).version == 3
  manifest['delivery'] = 'usb'
  monkeypatch.setattr(big_model_catalog, 'last_vehicle_is_pv5', lambda: False)
  assert daemon.initial_protocol(mode).version == 3
