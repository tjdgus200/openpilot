"""PV5 AR high quality: admission, fallback, media isolation and real HEVC loopback."""
from types import SimpleNamespace as NS
import socket
import time
from unittest.mock import patch

import pytest
import hud_ar_stream as stream
import hud_navi as nav
from hud_protocol import Publisher, SnapshotBuilder


class Inputs(dict):
  def __init__(self):
    super().__init__(carParams=NS(carFingerprint='KIA_PV5', notCar=False),
                     carState=NS(gearShifter='drive', canValid=True, canTimeout=False),
                     selfdriveState=NS(alertStatus='normal'))
    self.alive = dict.fromkeys(self, True)
    self.valid = self.alive.copy()
    self.recv_time = {'carState': 10.}
    self.logMonoTime = {'carState': 10_000_000_000}


def settings():
  return {'ClusterHudScreenMode': 'MTE=', 'Pv5ArHighQuality': 'MQ==', 'IsOnroad': 'MQ=='}


@pytest.mark.parametrize('name,bad', [('ClusterHudScreenMode', 'OA=='), ('Pv5ArHighQuality', 'MA=='),
                                      ('Pv5ArHighQuality', 'Mg=='), ('IsOnroad', 'MA==')])
def test_requires_live_explicit_option(name, bad):
  sm, params = Inputs(), settings()
  assert stream.eligible(sm, params, 10.1)
  params[name] = bad
  assert not stream.eligible(sm, params, 10.1)
  del params[name]
  assert not stream.eligible(sm, params, 10.1)


@pytest.mark.parametrize('field,attr,value', [
  ('carParams', 'notCar', True), ('carParams', 'carFingerprint', 'OTHER'),
  ('carState', 'gearShifter', 'park'), ('carState', 'gearShifter', 'reverse'), ('carState', 'gearShifter', 'neutral'),
  ('carState', 'canValid', False), ('carState', 'canTimeout', True), ('selfdriveState', 'alertStatus', 'critical')])
def test_driver_display_scope(field, attr, value):
  sm = Inputs()
  setattr(sm[field], attr, value)
  assert not stream.eligible(sm, settings(), 10.1)


def link(session, now, ready=0):
  return dict(state='ready', peer={'carrot_host': 'jetson'}, updated=now, telemetry_updated=now,
              telemetry={'carrot_hud_connected': True, stream.FIELD: session * 2 + ready})


def test_request_expires_and_closes_on_cancel():
  builder = SnapshotBuilder.__new__(SnapshotBuilder)
  builder.sm, builder.settings, builder.road_socket = Inputs(), settings(), object()
  sid = builder.update_road(10.1, ({}, {}))
  assert sid and not builder.road_displayed
  sender = builder.road_sender
  assert sender.thread is None
  assert stream.feedback(link(sid, 10), sid, 10.1) == 1
  assert stream.feedback(link(sid, 10, 1), sid, 10.1) == 2
  assert stream.feedback(link(sid, 10), sid + 1, 10.1) == 0
  assert stream.feedback(link(sid, 10), sid, 13.1) == 0
  current = link(sid, 10, 1)
  with patch('hud_ar_stream.time.monotonic', return_value=10.15), patch('hud_ar_stream.threading.Thread'):
    sender.last_sent = 10.12
    assert builder.update_road(10.15, (current, {})) == sid and builder.road_displayed
    sender.last_sent = 9.
    assert builder.update_road(10.15, (current, {})) == sid and not builder.road_displayed
  assert builder.update_road(10.4, (current, {})) is None and sender.closed and not builder.road_displayed
  assert builder.update_road(10.2, (current, {})) != sid
  builder.settings['Pv5ArHighQuality'] = 'MA=='
  assert builder.update_road(10.2, (current, {})) is None and builder.road_sender is None


def recording(ns, data, key=True, *, wide=False, sequence=30, size=(1344, 760)):
  from openpilot.cereal import log
  service = 'wideRoadEncodeData' if wide else 'roadEncodeData'
  return log.Event.new_message(**{service: dict(idx=dict(flags=8 if key else 0, frameId=71,
    timestampEof=ns, type='fullHEVC', encodeId=sequence, len=len(data)), width=size[0], height=size[1],
    header=b'', data=data)})


@pytest.mark.parametrize('wide', [False, True])
def test_encoded_source_fidelity(wide):
  ns = 20_000_000_000
  event = recording(ns, b'payload', wide=wide)
  sample = getattr(event, event.which())
  sample.header = b'configuration'
  capture, raw = stream.encoded(event, ns, wide)
  assert capture == ns and raw == stream.UNIT.pack(71, 30, 1) + b'configurationpayload'
  assert stream.encoded(event, ns, not wide) is None
  assert stream.encoded(event, ns - 1, wide) is None
  assert stream.encoded(event, ns + 250_000_000, wide) is None
  event.valid = False
  assert stream.encoded(event, ns, wide) is None
  event.valid = True
  sample.idx.flags = 0
  assert stream.encoded(event, ns, wide)[1] == stream.UNIT.pack(71, 30, 0) + b'payload'
  sample.idx.type = 'qcameraH264'
  assert stream.encoded(event, ns, wide) is None
  sample.idx.type = 'fullHEVC'
  sample.idx.len += 1
  assert stream.encoded(event, ns, wide) is None
  sample.idx.len -= 1
  sample.width = 384
  assert stream.encoded(event, ns, wide) is None


@pytest.mark.parametrize('wide,service', [(False, 'roadEncodeData'), (True, 'wideRoadEncodeData')])
def test_sender_subscribes_to_one_lens_and_waits_for_keyframes(wide, service):
  from openpilot.cereal import messaging
  channel, subscription = object(), object()
  sender = stream.RoadSender(channel, wide=wide)
  assert sender.wide is wide
  with pytest.raises(AttributeError):
    sender.wide = not wide

  now = 20.
  ns = 20_000_000_000
  sender.until = now + .35
  events = iter((
    recording(ns, b'initial dependent frame', key=False, wide=wide, sequence=27),
    recording(ns, b'initial keyframe', wide=wide, sequence=28),
    recording(ns, b'wrong lens keyframe', wide=not wide, sequence=29),
    recording(ns, b'dependent frame after wrong lens', key=False, wide=wide, sequence=30),
    recording(ns, b'keyframe lost on transport', wide=wide, sequence=31),
    recording(ns, b'dependent frame after send failure', key=False, wide=wide, sequence=32),
    recording(ns, b'last keyframe', wide=wide, sequence=33),
    recording(ns, b'last dependent frame', key=False, wide=wide, sequence=34),
  ))

  def receive(source):
    assert source is subscription
    event = next(events, None)
    if event is None:
      sender.close()
    return event

  with (patch.object(messaging, 'sub_sock', return_value=subscription) as subscribe,
        patch.object(messaging, 'recv_one', side_effect=receive),
        patch.object(stream, 'send_event', side_effect=(True, False, True, True)) as send,
        patch.object(stream.time, 'monotonic', return_value=now),
        patch.object(stream.time, 'monotonic_ns', return_value=ns)):
    sender._run()

  subscribe.assert_called_once_with(service, conflate=False, timeout=50)
  assert [(call.args[0], stream.UNIT.unpack_from(call.args[1]), call.args[2:]) for call in send.call_args_list] == [
    (channel, (71, sequence, independent), (nav.ROAD_PREFIX | sender.session, ns))
    for sequence, independent in ((28, 1), (31, 1), (33, 1), (34, 0))
  ]
  assert sender.last_sent == now


def test_idle_only_navigation_first():
  def client(sent):
    return NS(t=NS(send=lambda code, seq, parts: sent.append(parts[0])), _next_seq=lambda: 1)
  sent, chunks = [], [b'nav']
  publisher = NS(media_packet=lambda: chunks.pop() if chunks else None, road_active=True, road_packet=lambda: b'road',
                 defer_road_packet=lambda packet: None)
  nav.send_ready_after_reply(client(sent), publisher, fast_receiver=True, clock=lambda: 0., admit=lambda: True)
  assert sent == [b'nav'] + [b'road'] * 7
  sent.clear()
  ready = iter((True, False))
  nav.send_ready_after_reply(client(sent), publisher, fast_receiver=True, clock=lambda: 0., admit=lambda: next(ready))
  assert not sent and publisher._idle_media_pending is None
  nav.send_ready_after_reply(client(sent), publisher, fast_receiver=False, clock=lambda: 0.)
  assert not sent


def test_no_road_transmission_parked_or_stale(tmp_path):
  pub = Publisher.__new__(Publisher)
  pub.media_socket, pub.park_telemetry_only, pub.last_sent = object(), False, time.monotonic()
  packet = next(nav.fragments(b'data', nav.ROAD_PREFIX | 1, time.monotonic_ns() - 500_000_000))
  pub.road_socket = NS(recv=lambda size: packet)
  publish_sender_snapshot(pub, tmp_path, b'{"pv5_ar_hevc":1}')
  assert pub.road_packet() is None
  packet = next(nav.fragments(b'data', nav.ROAD_PREFIX | 1, time.monotonic_ns()))
  assert pub.road_packet() == packet
  pub.park_telemetry_only = True
  assert pub.road_packet() is None
  pub.park_telemetry_only = False
  pub.last_sent -= .4
  assert pub.road_packet() is None


@pytest.mark.parametrize('wide,size', [(False, (1344, 760)), (True, (1928, 1208))])
def test_real_recording_transport(wide, size, tmp_path):
  from test_hud_ar_hevc import _annex_b_frames
  from hud_ar_hevc import RoadDecoder
  # Unique local test socket, not the running HUD.
  compressed = _annex_b_frames(*size)[0]
  address = '\0pv5-test-' + str(time.monotonic_ns())
  with patch.object(nav, 'ROAD_ADDRESS', address), patch.object(stream, 'ROAD_ADDRESS', address):
    view = stream.RoadView(287)
    forward = nav.HostForwarder()
    sender, receiver = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    try:
      assert isinstance(view.decoder, RoadDecoder)
      end = time.monotonic() + 6.
      while time.monotonic() < end and not view.decoder.available():
        time.sleep(.005)
      view.seen = time.monotonic()
      assert stream.receiver_status(view.seen) == 574
      ns = time.monotonic_ns()
      captured, unit = stream.encoded(recording(ns, compressed, wide=wide, size=size), ns, wide)
      assert nav.send_event(sender, unit, nav.ROAD_PREFIX | 287, captured)
      pub = Publisher.__new__(Publisher)
      pub.road_socket, pub.road_active = receiver, True
      receiver.setblocking(False)
      pub.park_telemetry_only, pub.last_sent = False, time.monotonic()
      pub.media_socket = NS(recv=lambda size: None)
      publish_sender_snapshot(pub, tmp_path, b'{"pv5_ar_wide_hevc":287}' if wide else b'{"pv5_ar_hevc":287}')
      transport = NS(send=lambda code, seq, parts: forward.send(parts[0]))
      nav.send_ready_after_reply(NS(t=transport, _next_seq=lambda: 1), pub, fast_receiver=True, clock=lambda: 0.)
      end = time.monotonic() + 1.
      while time.monotonic() < end and view.decoder.latest() is None:
        time.sleep(.002)
      result = view.decoder.latest()
      assert result is not None
      assert result[0] == 71 and round(result[1] * 1e9) == ns
      assert result[2:4] == size and len(result[4]) == size[0] * size[1] * 3
    finally:
      view.close()
      sender.close()
      receiver.close()
      forward.close()
    assert not stream.receiver_status(time.monotonic())


def publish_sender_snapshot(pub, tmp_path, body):
  from hud_protocol import HEADER
  pub.path = tmp_path / 'snapshot'
  pub.path.write_bytes(HEADER.pack(time.monotonic()) + body)
  assert pub.packet() is not None


class FragmentQueue(list):
  def recv(self, size):
    if not self:
      raise BlockingIOError
    return self.pop(0)


@pytest.fixture
def idle_window(tmp_path, monkeypatch):
  now = [10.]
  monkeypatch.setattr(time, 'monotonic', lambda: now[0])
  monkeypatch.setattr(time, 'monotonic_ns', lambda: round(now[0] * 1e9))
  pub = Publisher.__new__(Publisher)
  pub.path, pub.last_sent = tmp_path / 'snapshot', 0.
  pub.media_socket, pub.road_socket = FragmentQueue(), FragmentQueue()
  sent = []
  client = NS(t=NS(send=lambda code, seq, parts: sent.extend(parts)), _next_seq=lambda: 1)

  def snapshot(body):
    now[0] += .001
    publish_sender_snapshot(pub, tmp_path, body)

  def send(admit=lambda: True, fast=True):
    nav.send_ready_after_reply(client, pub, fast_receiver=fast, clock=time.monotonic, admit=admit)

  snapshot(b'{"pv5_ar_hevc":7}')
  return NS(pub=pub, sent=sent, now=now, snapshot=snapshot, send=send, transport=client.t)


@pytest.mark.parametrize('interrupt', ['request', 'deadline'])
def test_interrupted_road_unit_resumes_once_after_navigation(idle_window, interrupt):
  w = idle_window
  raw = b'A' * nav.CHUNK + b'B' * nav.CHUNK + b'end'
  epoch, capture = nav.ROAD_PREFIX | 7, time.monotonic_ns()
  packets = list(nav.fragments(raw, epoch, capture))
  w.pub.road_socket.extend(packets)

  def admit():
    # Interrupt after consuming the middle fragment, before its USB write.
    return interrupt != 'request' or len(w.pub.road_socket) != 1

  class TimedQueue(FragmentQueue):
    def recv(self, size):
      packet = super().recv(size)
      if len(self) == 1:
        w.now[0] += .003
      return packet

  if interrupt == 'deadline':
    w.pub.road_socket = TimedQueue(packets)
    w.snapshot(b'{"pv5_ar_hevc":7}')
  w.send(admit)
  assert w.sent == packets[:1]
  navigation = next(nav.fragments(b'overlay', 2, 3))
  w.pub.media_socket.append(navigation)
  w.send()
  w.send()
  assert w.sent == [packets[0], navigation, *packets[1:]]
  assembler = nav.Assembler()
  assert [assembler.feed(packet, time.monotonic()) for packet in w.sent if packet != navigation] == [
    None, None, (epoch, capture, raw)]


@pytest.mark.parametrize('change', ['stale_capture', 'stale_snapshot', 'park', 'session', 'lens', 'socket', 'legacy'])
def test_interrupted_road_fragment_requires_current_context(idle_window, change):
  w = idle_window
  if change == 'stale_snapshot':
    w.now[0] += .29
  capture = time.monotonic_ns() - (290_000_000 if change == 'stale_capture' else 0)
  w.pub.road_socket.extend(nav.fragments(b'old', nav.ROAD_PREFIX | 7, capture))
  w.send(admit=lambda: bool(w.pub.road_socket))
  assert not w.sent and not w.pub.road_socket
  if change in ('stale_capture', 'stale_snapshot'):
    w.now[0] += .02
  elif change == 'socket':
    w.pub.road_socket = FragmentQueue()
  elif change != 'legacy':
    w.snapshot({'park': b'{"park_telemetry_only":1}', 'session': b'{"pv5_ar_hevc":8}',
                'lens': b'{"pv5_ar_wide_hevc":7}'}[change])
  w.send(fast=change != 'legacy')
  assert not w.sent


def test_interrupted_road_write_error_has_no_retry(idle_window):
  w = idle_window
  packets = list(nav.fragments(b'A' * nav.CHUNK + b'end', nav.ROAD_PREFIX | 7, time.monotonic_ns()))
  w.pub.road_socket.extend(packets)
  w.send(admit=lambda: bool(w.pub.road_socket))
  assert w.sent == packets[:1]
  with patch.object(w.transport, 'send', side_effect=OSError('write outcome unknown')) as write:
    with pytest.raises(OSError, match='write outcome unknown'):
      w.send()
    assert [call.args[2] for call in write.call_args_list] == [[packets[1]]]
  w.send()
  assert w.sent == packets[:1]


def test_repeated_interruptions_across_live_snapshots(idle_window):
  w = idle_window
  epoch, capture = nav.ROAD_PREFIX | 7, time.monotonic_ns()
  raw = b'A' * nav.CHUNK + b'end'
  packets = list(nav.fragments(raw, epoch, capture))
  w.pub.road_socket.extend(packets)
  w.send(admit=lambda: bool(w.pub.road_socket))
  for _ in range(2):
    w.snapshot(b'{"pv5_ar_hevc":7}')
    answers = iter((True, False))
    w.send(admit=lambda: next(answers))
    assert w.sent == packets[:1]
  w.send()
  w.send()
  assert w.sent == packets
  assembler = nav.Assembler()
  assert [assembler.feed(p, time.monotonic()) for p in w.sent] == [None, (epoch, capture, raw)]


def test_park_resume_discards_held_and_queued_old_session(idle_window):
  w = idle_window
  old, queued, current = [next(nav.fragments(raw, nav.ROAD_PREFIX | session, time.monotonic_ns()))
                          for raw, session in ((b'held', 7), (b'queued', 7), (b'current', 8))]
  w.pub.road_socket.append(old)
  w.send(admit=lambda: bool(w.pub.road_socket))
  assert not w.sent and not w.pub.road_socket
  w.snapshot(b'{"park_telemetry_only":1}')
  w.send()
  w.pub.road_socket.extend((queued, current))
  w.snapshot(b'{"pv5_ar_hevc":8}')
  w.send()
  w.send()
  assert w.sent == [current]
