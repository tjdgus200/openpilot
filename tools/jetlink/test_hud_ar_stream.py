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


def recording(ns, data, key=True):
  from openpilot.cereal import log
  return log.Event.new_message(roadEncodeData=dict(idx=dict(flags=8 if key else 0, frameId=71,
    timestampEof=ns, type='fullHEVC', encodeId=30, len=len(data)), width=1344, height=760,
    header=data[:0], data=data))


def test_encoded_source_fidelity():
  ns = 20_000_000_000
  event = recording(ns, b'payload')
  event.roadEncodeData.header = b'configuration'
  capture, raw = stream.encoded(event, ns)
  assert capture == ns and raw == stream.UNIT.pack(71, 30, 1) + b'configurationpayload'
  assert stream.encoded(event, ns - 1) is None and stream.encoded(event, ns + 250_000_000) is None
  event.roadEncodeData.idx.flags = 0
  assert stream.encoded(event, ns)[1] == stream.UNIT.pack(71, 30, 0) + b'payload'
  event.roadEncodeData.idx.len += 1
  assert stream.encoded(event, ns) is None
  event.roadEncodeData.idx.len -= 1
  event.roadEncodeData.width = 384
  assert stream.encoded(event, ns) is None


def test_idle_only_navigation_first():
  def client(sent):
    return NS(t=NS(send=lambda code, seq, parts: sent.append(parts[0])), _next_seq=lambda: 1)
  sent, chunks = [], [b'nav']
  publisher = NS(media_packet=lambda: chunks.pop() if chunks else None, road_active=True, road_packet=lambda: b'road')
  nav.send_ready_after_reply(client(sent), publisher, fast_receiver=True, clock=lambda: 0., admit=lambda: True)
  assert sent == [b'nav'] + [b'road'] * 7
  sent.clear()
  ready = iter((True, False))
  nav.send_ready_after_reply(client(sent), publisher, fast_receiver=True, clock=lambda: 0., admit=lambda: next(ready))
  assert not sent and publisher._idle_media_pending is None
  nav.send_ready_after_reply(client(sent), publisher, fast_receiver=False, clock=lambda: 0.)
  assert not sent


def test_no_road_transmission_parked_or_stale():
  pub = Publisher.__new__(Publisher)
  pub.media_socket, pub.park_telemetry_only, pub.last_sent = object(), False, time.monotonic()
  packet = next(nav.fragments(b'data', nav.ROAD_PREFIX | 1, time.monotonic_ns() - 500_000_000))
  pub.road_socket = NS(recv=lambda size: packet)
  assert pub.road_packet() is None
  packet = next(nav.fragments(b'data', nav.ROAD_PREFIX | 1, time.monotonic_ns()))
  assert pub.road_packet() == packet
  pub.park_telemetry_only = True
  assert pub.road_packet() is None
  pub.park_telemetry_only = False
  pub.last_sent -= .4
  assert pub.road_packet() is None


def test_real_recording_transport():
  from test_hud_ar_hevc import _annex_b_frames
  from hud_ar_hevc import RoadDecoder
  # Unique local test socket, not the running HUD.
  compressed = _annex_b_frames(1344, 760)[0]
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
      captured, unit = stream.encoded(recording(ns, compressed), ns)
      assert nav.send_event(sender, unit, nav.ROAD_PREFIX | 287, captured)
      pub = Publisher.__new__(Publisher)
      pub.road_socket, pub.road_active = receiver, True
      receiver.setblocking(False)
      pub.park_telemetry_only, pub.last_sent = False, time.monotonic()
      pub.media_socket = NS(recv=lambda size: None)
      transport = NS(send=lambda code, seq, parts: forward.send(parts[0]))
      nav.send_ready_after_reply(NS(t=transport, _next_seq=lambda: 1), pub, fast_receiver=True, clock=lambda: 0.)
      end = time.monotonic() + 1.
      while time.monotonic() < end and view.decoder.latest() is None:
        time.sleep(.002)
      result = view.decoder.latest()
      assert result is not None
      assert result[0] == 71 and round(result[1] * 1e9) == ns
      assert result[2:4] == (1344, 760) and len(result[4]) == 1344 * 760 * 3
    finally:
      view.close()
      sender.close()
      receiver.close()
      forward.close()
    assert not stream.receiver_status(time.monotonic())
