"""Regression coverage for Jetlink's layout-dependent phone map relay."""
from copy import copy
import json
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'openpilot/selfdrive/carrot/cluster'))

import hud_navi
from hud_navi import HudMapGate, RemoteMediaSocket, fragments, map_requested


class MapPacket(SimpleNamespace):
  def as_builder(self):
    return copy(self)


def map_packet(sequence, message_type, *, session='first', kind='render', keyframe=False, present=True):
  return MapPacket(
    schemaVersion=1, sessionId=session, kind=kind, name='map_main',
    sequence=sequence, messageType=message_type, flags=int(keyframe), present=present,
    payload=b'map-data',
  )


@pytest.fixture
def receiver(monkeypatch):
  queued = []
  socket = Mock()
  def receive(size):
    if not queued:
      raise BlockingIOError
    return queued.pop(0)
  socket.recv.side_effect = receive
  with monkeypatch.context() as patch:
    patch.setattr(hud_navi.socket, 'socket', lambda *args: socket)
    return RemoteMediaSocket(), queued


@pytest.mark.parametrize('screen', range(-1, 12))
@pytest.mark.parametrize('camera', range(5))
def test_only_map_capable_layouts_request_map(screen, camera):
  expected = screen in (0, 6, 11) or (screen == -1 and camera in (2, 3, 4))
  assert map_requested(screen, camera) is expected


@pytest.mark.parametrize('screen', [8, 10])
def test_hidden_map_preserves_guidance_and_resumes_with_configuration_and_keyframe(screen):
  gate = HudMapGate()
  gate.set_requested(map_requested(screen, 0))
  config = map_packet(1, 2)
  keyframe = map_packet(2, 3, keyframe=True)
  dependent = map_packet(3, 3)
  guidance = SimpleNamespace(kind='image', name='tbt_next', messageType=1)
  assert list(gate.select(config)) == []
  assert list(gate.select(keyframe)) == []
  assert list(gate.select(dependent)) == []
  assert list(gate.select(guidance)) == [(guidance, None)]

  gate.set_requested(map_requested(6, 0))
  assert list(gate.select(map_packet(4, 3))) == []
  fresh_keyframe = map_packet(5, 3, keyframe=True)
  assert list(gate.select(fresh_keyframe)) == [(config, 'render'), (fresh_keyframe, None)]
  # The relay must not mutate the input consumed by comma-side clients.
  assert config.kind == 'render' and config.payload == b'map-data'
  assert fresh_keyframe.flags == 1

  gate.set_requested(map_requested(0, 0))
  next_frame = map_packet(6, 3)
  assert list(gate.select(next_frame)) == [(next_frame, None)]
  gate.set_requested(map_requested(8, 0))
  assert list(gate.select(map_packet(7, 3))) == []
  gate.set_requested(map_requested(-1, 2))
  assert list(gate.select(map_packet(8, 3))) == []


def test_map_reconnect_does_not_reuse_an_old_session_configuration():
  gate = HudMapGate()
  gate.set_requested(False)
  assert list(gate.select(map_packet(1, 2))) == []
  gate.set_requested(True)

  new_session_delta = map_packet(1, 3, session='second')
  assert list(gate.select(new_session_delta)) == []
  config = map_packet(2, 2, session='second', kind='web_render')
  output = [*gate.select(config)]
  fresh_keyframe = map_packet(3, 3, session='second', keyframe=True)
  output.extend(gate.select(fresh_keyframe))
  assert [(packet.sessionId, packet.sequence, override or packet.kind)
          for packet, override in output] == [('second', 2, 'render'), ('second', 3, 'render')]
  assert config.kind == 'web_render'


def test_map_bootstrap_requires_fresh_video_activity_and_ignores_cached_web_frames():
  gate = HudMapGate()
  params = Mock()
  gate.set_requested(False)
  assert list(gate.select(map_packet(1, 3, keyframe=True))) == []
  gate.request_bootstrap(1., params)
  gate.request_bootstrap(3., params)
  gate.set_requested(True)
  gate.request_bootstrap(5., params)
  jpeg = map_packet(2, 1)
  assert list(gate.select(jpeg)) == [(jpeg, None)]
  gate.request_bootstrap(7., params)
  assert list(gate.select(map_packet(3, 3, kind='web_render', keyframe=True))) == []
  gate.request_bootstrap(9., params)
  params.put_nonblocking.assert_not_called()

  assert list(gate.select(map_packet(4, 3, keyframe=True))) == []
  gate.request_bootstrap(10., params)
  gate.request_bootstrap(10.2, params)
  gate.request_bootstrap(15., params)
  assert params.put_nonblocking.call_count == 1
  assert params.put_nonblocking.call_args.args[0] == 'CarrotNaviWebBootstrapRequest'


def test_annex_b_keyframe_with_inline_parameter_sets_resumes_without_config_record():
  gate = HudMapGate()
  params = Mock()
  gate.set_requested(True)
  frame = map_packet(1, 3, keyframe=True)
  frame.payload = bytes.fromhex('000000016764001f 00000168ee3c80 00000001658884')
  assert list(gate.select(frame)) == [(frame, None)]

  dependent = map_packet(2, 3)
  assert list(gate.select(dependent)) == [(dependent, None)]
  gate.request_bootstrap(1., params)
  gate.request_bootstrap(5., params)
  params.put_nonblocking.assert_not_called()

  gate.set_requested(False)
  assert list(gate.select(map_packet(3, 3))) == []
  assert list(gate.select(frame)) == []
  gate.request_bootstrap(7., params)
  params.put_nonblocking.assert_not_called()


def test_gated_relay_reassembles_map_and_guidance_without_disturbing_transport_order(receiver):
  from openpilot.cereal import log

  gate = HudMapGate()
  reader, queued = receiver
  source_events = []
  relay_sequence = 0

  def submit(media):
    nonlocal relay_sequence
    event = log.Event.new_message(carrotNaviMedia=vars(media))
    source_events.append(event.to_bytes())
    for outgoing, kind_override in gate.select(event.as_reader().carrotNaviMedia):
      body = outgoing.to_dict()
      if kind_override is not None:
        body['kind'] = kind_override
      encoded = log.Event.new_message(carrotNaviMedia=body).to_bytes()
      relay_sequence += 1
      queued.extend(fragments(encoded, 42, relay_sequence))

  guidance = map_packet(1, 1, kind='image')
  guidance.name = 'tbt_next'
  gate.set_requested(False)
  submit(map_packet(1, 2))
  submit(map_packet(2, 3, keyframe=True))
  submit(guidance)
  hidden = [event.carrotNaviMedia for event in reader.drain()]
  assert [(media.kind, media.name, media.sequence) for media in hidden] == [('image', 'tbt_next', 1)]

  gate.set_requested(True)
  submit(map_packet(3, 3))
  keyframe = map_packet(4, 3, keyframe=True)
  keyframe.payload = b'k' * (96 * 1024)
  submit(keyframe)
  submit(map_packet(5, 3))
  visible = [event.carrotNaviMedia for event in reader.drain()]
  assert [(media.messageType, media.sequence) for media in visible] == [(2, 1), (3, 4), (3, 5)]
  assert bytes(visible[1].payload) == keyframe.payload
  assert reader.previous == (42, 4)

  # The original cereal stream retains the frames hidden by the Jetlink gate.
  original_map_sequences = []
  for raw in source_events:
    with log.Event.from_bytes(raw) as event:
      if event.carrotNaviMedia.kind == 'render':
        original_map_sequences.append(event.carrotNaviMedia.sequence)
  assert original_map_sequences == [1, 2, 3, 4, 5]


@pytest.mark.parametrize('kind', ['render', 'image'])
def test_receiver_mode_change_discards_only_inflight_map_video(receiver, kind):
  from openpilot.cereal import log

  reader, queued = receiver
  pending = map_packet(1, 3, kind=kind, keyframe=True)
  if kind == 'image':
    pending.name, pending.messageType = 'tbt_next', 1
  pending.payload = b'k' * (3 * hud_navi.CHUNK)
  parts = list(fragments(log.Event.new_message(carrotNaviMedia=vars(pending)).to_bytes(), 10, 1))
  queued.append(parts[0])
  assert reader.drain() == []
  reader.set_map_requested(False)
  reader.set_map_requested(True)
  queued.extend(parts[1:])
  assert [event.carrotNaviMedia.kind for event in reader.drain()] == (['image'] if kind == 'image' else [])

  for sequence, keyframe in ((2, False), (3, True), (4, False)):
    body = log.Event.new_message(carrotNaviMedia=vars(map_packet(sequence, 3, keyframe=keyframe)))
    queued.extend(fragments(body.to_bytes(), 10, sequence))
  assert [event.carrotNaviMedia.sequence for event in reader.drain()] == [3, 4]


def test_receiver_reconnect_waits_for_new_keyframe_and_keeps_guidance(receiver):
  from openpilot.cereal import log

  reader, queued = receiver
  reader.set_map_requested(True)
  reader.on_map_reconnect = Mock()

  def submit(epoch, relay_sequence, media):
    body = log.Event.new_message(carrotNaviMedia=vars(media))
    queued.extend(fragments(body.to_bytes(), epoch, relay_sequence))

  guidance = map_packet(1, 1, kind='image')
  guidance.name = 'tbt_next'
  submit(10, 1, map_packet(3, 3, keyframe=True))
  submit(10, 2, guidance)
  submit(11, 1, map_packet(4, 3))
  submit(11, 2, map_packet(5, 3, keyframe=True))
  submit(11, 3, map_packet(6, 3))
  assert [(event.carrotNaviMedia.kind, event.carrotNaviMedia.sequence) for event in reader.drain()] == [
    ('image', 1), ('render', 5), ('render', 6),
  ]
  reader.on_map_reconnect.assert_called_once_with()


def test_hidden_map_releases_decoder_while_dropping_inflight_result_and_queued_frames(receiver):
  from openpilot.cereal import log
  from cluster_navi_source import DecodedH264Frame, H264DecodeWorker, NaviIpcMediaSource

  reader, queued = receiver
  messaging = SimpleNamespace(sub_sock=lambda *args, **kwargs: reader, drain_sock=lambda socket: socket.drain())
  source = NaviIpcMediaSource(messaging)
  decoder_started = threading.Event()
  finish_decode = threading.Event()
  decoder_closed = threading.Event()
  decoded = []

  class Decoder:
    def decode(self, payload, *, sequence, **kwargs):
      decoded.append(sequence)
      if sequence == 2:
        decoder_started.set()
        assert finish_decode.wait(2.)
      return DecodedH264Frame(2, 2, (b'yyyy', b'u', b'v'), (2, 1, 1))

    def reset(self):
      pass

    def close(self):
      decoder_closed.set()

  source._h264_worker = H264DecodeWorker(decoder_factory=Decoder)
  reader.on_map_reconnect = source.clear_map
  pump = hud_navi.MediaPump(source)
  relay_sequence = 0

  def submit(media):
    nonlocal relay_sequence
    relay_sequence += 1
    body = log.Event.new_message(carrotNaviMedia=vars(media))
    queued.extend(fragments(body.to_bytes(), 10, relay_sequence))

  def wait_for(predicate):
    deadline = time.monotonic() + 1.5
    while not predicate():
      assert time.monotonic() < deadline
      time.sleep(.005)

  def media_keys():
    return [frame.key for frame in pump.update(None).media]

  try:
    guidance = map_packet(1, 1, kind='image')
    guidance.name = 'tbt_next'
    pump.set_map_requested(True)
    wait_for(lambda: pump.snapshot[2] == pump.map_demand[0])
    submit(map_packet(1, 2))
    submit(map_packet(2, 3, keyframe=True))
    submit(map_packet(3, 3))
    submit(guidance)
    assert decoder_started.wait(1.)
    wait_for(lambda: pump.update(None).received_count == 4)

    pump.set_map_requested(False)
    wait_for(lambda: pump.snapshot[2] == pump.map_demand[0])
    assert not reader.map_requested
    assert media_keys() == ['image:tbt_next']
    finish_decode.set()
    assert decoder_closed.wait(1.)
    closed_at = time.monotonic()
    wait_for(lambda: pump.snapshot[0] >= closed_at)
    assert decoded == [2]
    assert media_keys() == ['image:tbt_next']

    pump.set_map_requested(True)
    wait_for(lambda: pump.snapshot[2] == pump.map_demand[0])
    submit(map_packet(4, 3))
    submit(map_packet(5, 3, keyframe=True))
    wait_for(lambda: media_keys() == ['image:tbt_next', 'render:map_main'])
    assert decoded == [2, 5]
    assert pump.update(None).media[-1].sequence == 5
  finally:
    finish_decode.set()
    pump.close()


@pytest.mark.parametrize('capable', [False, True])
@pytest.mark.parametrize('usb', [False, True])
def test_map_gate_is_negotiated_only_on_supported_jetson_display_links(monkeypatch, capable, usb):
  import hud_wifi

  legacy = Mock()
  wifi = Mock()
  monkeypatch.setattr(hud_wifi, 'WifiPublisher', wifi)
  peer = {
    'carrot_host': 'jetson',
    hud_wifi.USB_CAPABILITY: usb,
    hud_wifi.CAPABILITY: not usb,
    'carrot_hud_v1': True,
    'carrot_navi_v1': True,
    'carrot_navi_pump_v1': True,
  }
  if capable:
    peer[hud_navi.MAP_DEMAND_CAPABILITY] = True
  client = object()
  options = {'map_demand': True} if capable else {}
  if usb:
    assert hud_wifi.publisher(client, peer, legacy) is legacy.return_value
    legacy.assert_called_once_with(navi=True, nav_map=True, **options)
    wifi.assert_not_called()
  else:
    assert hud_wifi.publisher(client, peer, legacy) is wifi.return_value
    wifi.assert_called_once_with(client, **options)
    legacy.assert_not_called()

  peer['carrot_host'] = 'pc'
  legacy.reset_mock()
  assert hud_wifi.publisher(client, peer, legacy) is legacy.return_value
  legacy.assert_called_once_with(navi=True)


@pytest.fixture
def link_status(tmp_path, monkeypatch):
  from openpilot.common import jetlink_status

  path = tmp_path / 'link.json'
  monkeypatch.setattr(jetlink_status, 'LINK_STATUS', path)
  return path


def feedback_status(request, *, updated=20., telemetry_updated=20., host='jetson'):
  return {
    'updated': updated,
    'state': 'ready',
    'peer': {'carrot_host': host},
    'telemetry_updated': telemetry_updated,
    'telemetry': {'carrot_hud_connected': True, 'carrot_navi_map_requested': request},
  }


@pytest.mark.parametrize(('status', 'expected'), [
  (None, None),
  ('invalid json', None),
  ({'updated': 20.}, None),
  (feedback_status(False), False),
  (feedback_status(True), True),
  (feedback_status(False, updated=16.), None),
  (feedback_status(False, telemetry_updated=15.), None),
  (feedback_status(False, telemetry_updated=21.), None),
  (feedback_status(False, telemetry_updated='20.'), None),
  (feedback_status(False, host='mac'), None),
  (feedback_status('false'), None),
  (feedback_status(0), None),
])
def test_only_fresh_boolean_feedback_from_jetson_controls_map(link_status, status, expected):
  if status is not None:
    link_status.write_text(status if isinstance(status, str) else json.dumps(status))
  assert hud_navi.map_feedback(20.) is expected


@pytest.fixture
def replay_publisher(monkeypatch, tmp_path, link_status):
  import ctypes
  from openpilot import cereal
  from openpilot.cereal import log
  from openpilot.common import display_scheduling

  current_time = 0.
  clock = SimpleNamespace(monotonic=lambda: current_time, monotonic_ns=lambda: int(current_time * 1e9))
  device_params = SimpleNamespace(get_bool=lambda key: True, put_nonblocking=Mock())
  monkeypatch.setattr(ctypes, 'CDLL', lambda *_: SimpleNamespace(prctl=Mock()))
  monkeypatch.setattr(display_scheduling, 'DisplayScheduler', Mock())
  monkeypatch.setitem(sys.modules, 'openpilot.common.params', SimpleNamespace(Params=lambda: device_params))
  monkeypatch.setattr(hud_navi, 'time', clock)
  monkeypatch.setattr(hud_navi, 'STATUS', tmp_path / 'status.json')
  monkeypatch.setattr(hud_navi.socket, 'socket', Mock())

  def replay(records, *, capable=True):
    source = iter(records)

    def receive(_):
      nonlocal current_time
      current_time, status, media = next(source)
      if status is None:
        link_status.unlink(missing_ok=True)
      else:
        link_status.write_text(json.dumps(status))
      return log.Event.new_message(logMonoTime=clock.monotonic_ns(), carrotNaviMedia=vars(media)).as_reader()

    messaging = SimpleNamespace(sub_sock=Mock(), recv_one=receive,
                                new_message=lambda key, **kw: log.Event.new_message(**{key: {}}, **kw))
    monkeypatch.setattr(cereal, 'messaging', messaging, raising=False)

    forwarded = []
    def send(_, raw, epoch, sequence):
      with log.Event.from_bytes(raw) as event:
        media = event.carrotNaviMedia
        forwarded.append((sequence, media.kind, media.sequence, bytes(media.payload)))
      return True
    monkeypatch.setattr(hud_navi, 'send_event', send)

    with pytest.raises(StopIteration):
      hud_navi.publish(7, map_demand=capable)
    return forwarded, device_params.put_nonblocking

  return replay


@pytest.mark.parametrize(('capable', 'status', 'expected'), [
  (True, feedback_status(map_requested(8, 0)), ['image']),
  (True, feedback_status(map_requested(6, 0)), ['render', 'render', 'image']),
  (True, feedback_status(False, telemetry_updated=15.), ['render', 'render', 'image']),
  (True, feedback_status('false'), ['render', 'render', 'image']),
  (True, None, ['render', 'render', 'image']),
  (False, feedback_status(False), ['render', 'render', 'image']),
])
def test_publisher_filters_only_fresh_hud_feedback_and_leaves_guidance_unchanged(
    replay_publisher, capable, status, expected):
  guidance = map_packet(1, 1, kind='image')
  guidance.name = 'tbt_next'
  records = [(20., status, media) for media in (map_packet(1, 2), map_packet(2, 3, keyframe=True), guidance)]
  forwarded, bootstrap = replay_publisher(records, capable=capable)
  assert [(relay, kind) for relay, kind, _, _ in forwarded] == list(enumerate(expected, 1))
  bootstrap.assert_not_called()


def test_codec_change_during_stale_feedback_never_replays_previous_config(replay_publisher):
  tracked = feedback_status(True)
  stale = feedback_status(True, updated=25., telemetry_updated=20.)
  resumed = feedback_status(True, updated=26., telemetry_updated=26.)
  old_config = map_packet(1, 2)
  old_config.payload = b'old-config'
  changed_config = map_packet(3, 2)
  changed_config.payload = b'new-config'
  web_config = copy(changed_config)
  web_config.kind = 'web_render'
  forwarded, bootstrap = replay_publisher([
    (20., tracked, old_config),
    (20., tracked, map_packet(2, 3, keyframe=True)),
    (25., stale, changed_config),
    (25., stale, map_packet(4, 3, keyframe=True)),
    (26., resumed, map_packet(5, 3, keyframe=True)),
    (26., resumed, web_config),
    (26., resumed, map_packet(6, 3, keyframe=True)),
  ])
  assert [(sequence, payload) for _, _, sequence, payload in forwarded] == [
    (1, b'old-config'), (2, b'map-data'), (3, b'new-config'), (4, b'map-data'),
    (3, b'new-config'), (6, b'map-data'),
  ]
  assert bootstrap.call_count == 1
