"""Bounded, ordered navigation media fragments alongside Jetlink inference."""
import os
import json
from pathlib import Path
import socket
import struct
import time
import threading
from dataclasses import replace
from secrets import token_hex

CAPABILITY = 'carrot_navi_v1'
PUMP_CAPABILITY = 'carrot_navi_pump_v1'
MAP_DEMAND_CAPABILITY = 'carrot_navi_map_demand_v1'
MAP_DEMAND_FIELD = 'carrot_navi_map_requested'
MAP_KEY = 'render:map_main'
MESSAGE = 0x4001
ADDRESS = '\0carrot-jetlink-navi'
# Reserve the upper half of the monotonic-nanosecond epoch space for
# session-scoped front camera fragments. No change to the H.264 assembler.
ROAD_PREFIX = 0xEAC5000000000000
ROAD_MASK = 0xFFFFFFFF80000000
ROAD_ADDRESS = '\0carrot-jetlink-pv5-ar'
HEADER = struct.Struct('<QQII')  # Publisher epoch, event id, offset, event length.
CHUNK = 32 * 1024
MAX_EVENT = 1024 * 1024
# Only the low-priority navigation child waits. Keep the fallback deadline
# compatible with the original one-fragment-per-window receiver cadence.
EVENT_SEND_TIMEOUT = 1.8
STATUS = Path('/dev/shm/carrot-jetlink-navi-status.json')


def map_requested(screen_mode, camera_mode):
  from openpilot.selfdrive.carrot.cluster.cluster_config import (
    CLUSTER_SCREEN_MODE_DEFAULT, CLUSTER_SCREEN_MODE_FULLSCREEN_3D, CLUSTER_SCREEN_MODE_NAVI,
    CLUSTER_SCREEN_MODE_PV5_AR, cluster_camera_view_is_road_camera, normalize_cluster_screen_mode,
  )
  screen = normalize_cluster_screen_mode(screen_mode)
  return (screen in (CLUSTER_SCREEN_MODE_DEFAULT, CLUSTER_SCREEN_MODE_NAVI, CLUSTER_SCREEN_MODE_PV5_AR)
          or screen == CLUSTER_SCREEN_MODE_FULLSCREEN_3D and cluster_camera_view_is_road_camera(camera_mode))


def map_feedback(now):
  from openpilot.common.jetlink_status import LINK_STATUS, _fresh

  link = _fresh(LINK_STATUS, now)
  stamp = link.get('telemetry_updated')
  telemetry = link.get('telemetry')
  peer = link.get('peer')
  if (link.get('state') == 'ready' and isinstance(peer, dict) and peer.get('carrot_host') == 'jetson'
      and type(stamp) in (int, float) and 0 <= now - stamp < 4.
      and isinstance(telemetry, dict) and telemetry.get('carrot_hud_connected') is True):
    requested = telemetry.get(MAP_DEMAND_FIELD)
    if type(requested) is bool:
      return requested
  return None


def _annex_b_has_configured_idr(payload):
  """Find SPS and PPS before the first IDR without copying NAL units."""
  sps = pps = False
  offset = 0
  while (start := payload.find(b'\x00\x00\x01', offset, MAX_EVENT)) >= 0:
    offset = start + 3
    if offset >= len(payload) or offset >= MAX_EVENT:
      break
    nal_type = payload[offset] & 0x1F
    if nal_type == 5:
      return sps and pps
    sps = sps or nal_type == 7
    pps = pps or nal_type == 8
  return False


class HudMapGate:
  """Cache only codec configuration and reopen on a live independent frame."""
  def __init__(self):
    self.requested = None
    self.session = None
    self.config = None
    self.waiting = True
    self.bootstrap_at = 0.
    self.bootstrap_needed = False

  def set_requested(self, requested):
    if requested != self.requested:
      self.requested = requested
      self.waiting = True
      self.bootstrap_at = 0.
      self.bootstrap_needed = False
      if requested is None:
        self.session = None
        self.config = None

  def request_bootstrap(self, now, params):
    if self.bootstrap_needed and self.config is None and now >= self.bootstrap_at:
      self.bootstrap_at = now + 2.
      self.bootstrap_needed = False
      try:
        params.put_nonblocking('CarrotNaviWebBootstrapRequest', token_hex(16))
      except (OSError, RuntimeError, ValueError):
        pass

  def select(self, media):
    if media.name != 'map_main' or media.kind not in ('render', 'web_render'):
      return ((media, None),)
    if media.kind == 'web_render' and (media.sessionId != self.session or media.messageType != 2 or self.config is not None):
      return ()
    if media.sessionId != self.session:
      self.session = media.sessionId
      self.config = None
      self.waiting = True
      self.bootstrap_needed = False
    if not media.present or media.messageType == 4:
      self.config = None
      self.waiting = True
      self.bootstrap_needed = False
      return ((media, None),) if self.requested and media.kind == 'render' else ()
    if media.messageType == 2:
      self.config = media.as_builder() if 0 < len(media.payload) <= 64 * 1024 else None
      self.waiting = True
      self.bootstrap_needed = False
      return ()
    if not self.requested or media.kind != 'render':
      return ()
    if media.messageType == 1:
      return ((media, None),)
    if media.messageType != 3:
      return ()
    if media.flags & 1:
      if self.config is not None:
        self.waiting = False
        return ((self.config, 'render'), (media, None))
      if self.waiting and _annex_b_has_configured_idr(media.payload):
        self.waiting = self.bootstrap_needed = False
    if self.waiting:
      self.bootstrap_needed = self.config is None
      return ()
    return ((media, None),)


class MediaPump:
  """Receive/decode between display ticks, publishing one immutable dashboard.

  Only this worker owns the source. The display reads a snapshot without
  waiting for reception or decoding; H.264 ordering remains in the source.
  """
  def __init__(self, source):
    self.source = source
    self.navi_live = None
    self.map_demand = (0, None)
    self.snapshot = (time.monotonic(), source.update(None), 0)
    self.stopped = threading.Event()
    self.thread = threading.Thread(target=self._run, name='jetlink-navi-receive', daemon=True)
    self.thread.start()

  def _run(self):
    applied_map_demand = (0, None)
    while not self.stopped.is_set():
      started = time.monotonic()
      try:
        demand = self.map_demand
        if demand != applied_map_demand:
          self.source._socket.set_map_requested(demand[1])
          self.source.clear_map()
          applied_map_demand = demand
        dashboard = self.source.update(self.navi_live)
      except Exception as exc:
        dashboard = replace(self.snapshot[1], media=(), map_stream_stalled=True,
                            error=f'Navigation receiver: {type(exc).__name__}: {exc}'[:256])
      self.snapshot = (time.monotonic(), dashboard, applied_map_demand[0])
      self.stopped.wait(max(0., .01 - (time.monotonic() - started)))

  def update(self, navi_live):
    self.navi_live = navi_live
    stamp, dashboard, generation = self.snapshot
    age = max(0., time.monotonic() - stamp)
    if age > .5:
      return replace(dashboard, media=(), map_stream_stalled=True, error='Navigation receiver stale')
    if self.map_demand[0] != generation:
      return replace(dashboard, media=tuple(frame for frame in dashboard.media if frame.key != MAP_KEY),
                     map_frame_age_ms=None, map_stream_stalled=False)
    return dashboard

  def set_map_requested(self, requested):
    generation, previous = self.map_demand
    if requested != previous:
      self.map_demand = (generation + 1, requested)

  def close(self):
    self.stopped.set()
    self.thread.join(timeout=1.)
    if self.thread.is_alive():
      raise RuntimeError('Navigation receiver did not stop')
    self.source._h264_worker.close()
    self.source._socket.close()


def send_ready_during_inference(client, publisher, sent_at, *, clock=time.monotonic):
  """Admit one extra fragment early in the GPU window, never after its reply.

  The host's two queued messages plus one reader-owned message can hold the
  HUD snapshot, normal media fragment and this extra fragment during inference.
  More writes could block behind the GPU, so do not drain an arbitrary burst.
  Keep the existing transport watchdog: this is admission, not a write timeout.
  """
  if publisher is None or clock() - sent_at >= .004:
    return 0
  packet = publisher.media_packet()
  if packet:
    client.t.send(MESSAGE, client._next_seq(), [packet])
    return len(packet)
  return 0


def send_ready_after_reply(client, publisher, *, fast_receiver=False, clock=time.monotonic, admit=None):
  """Use the idle tail only after modeld has its inference result.

  Send at most two ready fragments (64 KiB), or eight (256 KiB) when the host
  advertises its independent receiver pump, after replying to modeld. Never wait for
  the producer. The 2 ms admission budget is checked before each send; a single
  USB write still uses the existing transport watchdog, not a hard 2 ms timeout.
  Legacy hosts retain the smaller burst for their display-tick datagram queue.
  """
  if publisher is None:
    return
  started = clock()
  deadline = started + .002
  sent = 0
  for _ in range(8 if fast_receiver else 2):
    if clock() >= deadline or (admit is not None and not admit()):
      break
    pending = getattr(publisher, '_idle_media_pending', None)
    publisher._idle_media_pending = None
    if pending and not 0 <= clock() - pending[0] < EVENT_SEND_TIMEOUT:
      pending = None
    packet = pending[1] if pending else publisher.media_packet()
    # Road media only uses slots left over after navigation media.
    if not packet and fast_receiver and getattr(publisher, 'road_active', False):
      packet = publisher.road_packet()
      if not packet:
        break
      if clock() >= deadline or (admit is not None and not admit()):
        # The producer socket read consumed the fragment. Preserve it only
        # when admission failed before any transport write was attempted.
        publisher.defer_road_packet(packet)
        break
      client.t.send(MESSAGE, client._next_seq(), [packet])
      sent += 1
      continue
    if not packet:
      break
    if clock() >= deadline or (admit is not None and not admit()):
      # A request can arrive while reading the nonblocking producer socket.
      # Retain exactly one unsent fragment; never drop part of an H.264 unit.
      publisher._idle_media_pending = (pending[0] if pending else clock(), packet)
      break
    client.t.send(MESSAGE, client._next_seq(), [packet])
    sent += 1
  stats = getattr(publisher, 'tail_stats', {'calls': 0, 'fragments': 0, 'max_ms': 0.})
  stats['calls'] += 1
  stats['fragments'] += sent
  stats['max_ms'] = max(stats['max_ms'], (clock()-started)*1000)
  publisher.tail_stats = stats


def fragments(raw, epoch, sequence):
  if not 0 < len(raw) <= MAX_EVENT:
    return
  for offset in range(0, len(raw), CHUNK):
    yield HEADER.pack(epoch, sequence, offset, len(raw)) + raw[offset:offset + CHUNK]


def send_event(sock, raw, epoch, sequence, *, timeout=EVENT_SEND_TIMEOUT):
  """Retain an unsent fragment across backpressure, with one event deadline.

  SOCK_SEQPACKET sends are atomic. A timed-out readiness poll sent nothing,
  so retry the same fragment rather than truncating the H.264 access unit.
  A stopped consumer still expires this bounded, display-only transaction.
  """
  if not 0 < len(raw) <= MAX_EVENT:
    return False
  deadline = time.monotonic() + timeout
  for packet in fragments(raw, epoch, sequence):
    while True:
      remaining = deadline - time.monotonic()
      if remaining <= 0:
        return False
      sock.settimeout(min(.5, remaining))
      try:
        if sock.send(packet) != len(packet):
          raise OSError('partial navigation SEQPACKET send')
        break
      except TimeoutError:
        continue
  return True


class Assembler:
  def __init__(self):
    self.key = None
    self.data = bytearray()
    self.started = 0.

  def reset(self):
    self.key = None
    self.data.clear()

  def feed(self, packet, now):
    if not HEADER.size < len(packet) <= HEADER.size + CHUNK:
      self.reset()
      return None
    epoch, sequence, offset, total = HEADER.unpack_from(packet)
    key = (epoch, sequence, total)
    data = packet[HEADER.size:]
    if not 0 < total <= MAX_EVENT or offset + len(data) > total:
      self.reset()
      return None
    if offset == 0:
      self.data.clear()
      self.key, self.started = key, now
    if key != self.key or offset != len(self.data) or not 0 <= now - self.started < 2:
      self.reset()
      return None
    self.data.extend(data)
    if len(self.data) != total:
      return None
    raw = bytes(self.data)
    self.reset()
    return epoch, sequence, raw


class HostForwarder:
  def __init__(self):
    self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    self.sock.setblocking(False)

  def send(self, packet):
    if HEADER.size < len(packet) <= HEADER.size + CHUNK:
      try:
        road = HEADER.unpack_from(packet)[0] & ROAD_MASK == ROAD_PREFIX
        self.sock.sendto(packet, ROAD_ADDRESS if road else ADDRESS)
      except OSError:
        pass  # Missing/slow renderer cannot block inference.

  def close(self):
    self.sock.close()


class RemoteMediaSocket:
  def __init__(self):
    self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024 * 1024)
    self.sock.bind(ADDRESS)
    self.sock.setblocking(False)
    self.assembler = Assembler()
    self.previous = None
    self.waiting = set()
    self.sequences = {}
    self.map_requested = True
    self.map_managed = False
    self.on_map_reconnect = None
    self.map_waiting = False
    self.map_transition_fragment = None

  def set_map_requested(self, requested):
    managed = requested is not None
    enabled = requested is not False
    if (self.map_managed, self.map_requested) != (managed, enabled):
      self.map_managed, self.map_requested = managed, enabled
      self.map_waiting = managed
      # Skip a map unit that straddled the transition. Other media may use
      # the same assembler and must still complete normally.
      self.map_transition_fragment = self.assembler.key if managed else None

  def drain(self):
    from openpilot.cereal import log
    result = []
    for _ in range(64):
      try:
        packet = self.sock.recv(CHUNK + HEADER.size + 1)
      except BlockingIOError:
        if self.assembler.key is not None and time.monotonic() - self.assembler.started >= 2:
          self.assembler.reset()
        break
      complete = self.assembler.feed(packet, time.monotonic())
      if complete is None:
        continue
      epoch, sequence, raw = complete
      if self.previous != (epoch, sequence - 1):
        self.waiting.update(self.sequences)
      if self.map_managed and self.previous is not None and self.previous[0] != epoch:
        self.map_waiting = True
        if self.on_map_reconnect is not None:
          self.on_map_reconnect()
        result = [event for event in result if not (event.carrotNaviMedia.kind == 'render'
                                                     and event.carrotNaviMedia.name == 'map_main')]
      self.previous = (epoch, sequence)
      try:
        with log.Event.from_bytes(raw) as reader:
          if reader.which() != 'carrotNaviMedia':
            continue
          d = reader.carrotNaviMedia
          is_map = d.kind == 'render' and d.name == 'map_main'
          if is_map:
            if (epoch, sequence, len(raw)) == self.map_transition_fragment:
              continue
            if not self.map_requested and d.present and d.messageType not in (2, 4):
              continue
            if d.messageType == 3 and self.map_waiting:
              if not d.flags & 1:
                continue
              self.map_waiting = False
          event = reader.as_builder()
        d = event.carrotNaviMedia
        key = (str(d.sessionId), str(d.kind), str(d.name))
        if key not in self.sequences and len(self.sequences) >= 64:
          self.sequences.clear()
          self.waiting.clear()
        previous = self.sequences.get(key)
        self.sequences[key] = d.sequence
        if d.messageType == 3:
          if previous is None or d.sequence != previous + 1:
            self.waiting.add(key)
          if d.flags & 1:
            self.waiting.discard(key)
          elif key in self.waiting:
            continue
        result.append(event)
      except Exception:
        self.waiting.update(self.sequences)
    return result

  def close(self):
    self.sock.close()


def publish(fd, *, map_demand=False):
  import ctypes
  import signal
  from openpilot.cereal import messaging
  from openpilot.common.display_scheduling import DisplayScheduler
  from openpilot.common.params import Params
  ctypes.CDLL(None).prctl(1, signal.SIGTERM, 0, 0, 0)
  if os.getppid() == 1:
    return
  scheduler = DisplayScheduler(7, enabled=True)
  params = Params()
  sock = socket.socket(fileno=fd)
  source = messaging.sub_sock('carrotNaviMedia', conflate=False, timeout=100)
  gate = HudMapGate() if map_demand else None
  next_feedback = 0.
  epoch = time.monotonic_ns()
  sequence = 0
  stats = dict(pid=os.getpid(), received=0, sent=0, stale=0, abandoned=0, send_max_ms=0.)
  next_status = 0.
  while True:
    now = time.monotonic()
    if now >= next_status:
      temporary = STATUS.with_suffix('.tmp')
      try:
        temporary.write_text(json.dumps(dict(updated=now, **stats)))
        os.replace(temporary, STATUS)
      except OSError:
        pass  # Diagnostics must not stop navigation delivery.
      next_status = now + 1
    scheduler.update(params.get_bool('IsOnroad'))
    # recv_one_or_none explicitly overrides the socket timeout and busy-spins
    # when navigation is idle. This wait wakes immediately on incoming media.
    event = messaging.recv_one(source)
    if event is None:
      continue
    stats['received'] += 1
    if not 0 <= time.monotonic_ns() - event.logMonoTime < 1_000_000_000:
      sequence += 1
      stats['stale'] += 1
      continue
    media = event.carrotNaviMedia
    if gate is not None and media.name == 'map_main' and media.kind in ('render', 'web_render'):
      now = time.monotonic()
      if now >= next_feedback:
        gate.set_requested(map_feedback(now))
        next_feedback = now + .25
      if gate.requested is not None:
        outgoing = gate.select(media)
        gate.request_bootstrap(now, params)
      else:
        outgoing = ((media, None),)
    else:
      outgoing = ((media, None),)
    for media, kind in outgoing:
      sequence += 1
      if kind is None:
        raw = event.as_builder().to_bytes()
      else:
        bootstrap = messaging.new_message('carrotNaviMedia', valid=True)
        bootstrap.carrotNaviMedia = media
        bootstrap.carrotNaviMedia.kind = kind
        raw = bootstrap.to_bytes()
      started = time.monotonic()
      complete = send_event(sock, raw, epoch, sequence)
      stats['sent' if complete else 'abandoned'] += 1
      stats['send_max_ms'] = max(stats['send_max_ms'], (time.monotonic() - started) * 1000)


if __name__ == '__main__':
  import sys
  publish(int(sys.argv[1]), map_demand='--map-demand' in sys.argv[2:])
