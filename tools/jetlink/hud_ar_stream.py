"""Optional PV5 AR camera over spare Jetlink media slots. Never drives model inputs."""
import math
import secrets
import socket
import struct
import threading
import time

from hud_navi import Assembler, CHUNK, HEADER, MAX_EVENT, ROAD_ADDRESS, ROAD_PREFIX, send_event

# Keep video and navigation in different queues. The envelope carries the
# connection epoch and EOF ns. Only compressed picture bytes cross the link.
UNIT = struct.Struct('<IIB')  # camera frame, encoder sequence, independent picture
FIELD = 'pv5_ar_hevc'
MAX_AGE = .35
KEYFRAME = 8
_owner = None


def eligible(sm, settings, now):
  if (settings.get('ClusterHudScreenMode') != 'MTE=' or settings.get('Pv5ArHighQuality') != 'MQ=='
      or settings.get('IsOnroad') != 'MQ==' or not sm.valid.get('carParams')
      or not sm.valid.get('carState') or not sm.alive.get('carState')):
    return False
  cp, cs = sm['carParams'], sm['carState']
  return (cp.carFingerprint == 'KIA_PV5' and not cp.notCar and str(cs.gearShifter) == 'drive'
          and cs.canValid and not cs.canTimeout and 0 <= now - sm.recv_time['carState'] < .3
          and 0 <= now - sm.logMonoTime['carState'] * 1e-9 < .3
          and not (sm.valid.get('selfdriveState') and str(sm['selfdriveState'].alertStatus) == 'critical'))


def feedback(link, session, now):
  """Old, parked and disconnected peers get JPEG only. 1 requests video, 2 confirms display."""
  try:
    stamp, telemetry = link['telemetry_updated'], link['telemetry']
    code = telemetry.get(FIELD)
    if (link['state'] == 'ready' and link['peer']['carrot_host'] == 'jetson'
        and 0 <= now - stamp < 3 and telemetry.get('carrot_hud_connected') is True
        and type(code) is int and code >> 1 == session):
      return 1 + (code & 1)
  except (KeyError, TypeError, AttributeError):
    pass
  return 0


def _encode_source(wide):
  return 'wideRoadEncodeData' if wide else 'roadEncodeData'


def encoded(event, now_ns, wide=False):
  service = _encode_source(wide)
  if not event.valid or event.which() != service:
    return None
  road = getattr(event, service)
  idx = road.idx
  if (str(idx.type) != 'fullHEVC' or (road.width, road.height) not in ((1928, 1208), (1344, 760))
      or not 0 < idx.len <= MAX_EVENT - UNIT.size or not 0 <= now_ns - idx.timestampEof < 250_000_000):
    return None
  key = bool(idx.flags & KEYFRAME)
  data = road.data
  if len(data) != idx.len:
    return None
  prefix = road.header if key else b''
  if UNIT.size + len(data) + len(prefix) > MAX_EVENT:
    return None
  return idx.timestampEof, UNIT.pack(idx.frameId, idx.encodeId, key) + prefix + data


class RoadSender:
  """Owned by the low priority snapshot child, not the inference USB owner."""
  def __init__(self, channel, wide=False):
    self.channel = channel
    self._wide = wide
    self.session = secrets.randbelow(2**31 - 1) + 1
    self.thread = None
    self.until = self.retry = self.last_sent = 0.
    self.closed = False

  @property
  def wide(self):
    return self._wide

  def update(self, link, now):
    ack = feedback(link, self.session, now)
    self.until = now + .35 if ack else 0.
    if ack and now >= self.retry and (self.thread is None or not self.thread.is_alive()):
      self.retry = now + 2.
      self.thread = threading.Thread(target=self._run, name='ar-road', daemon=True)
      self.thread.start()
    # Keep JPEG through decoder startup and restore it on source/decoder loss.
    return ack == 2 and self.last_sent > 0 and time.monotonic() - self.last_sent < .35

  def _run(self):
    try:
      from openpilot.cereal import messaging
      source = messaging.sub_sock(_encode_source(self.wide), conflate=False, timeout=50)
      need_key = True
      while not self.closed and time.monotonic() < self.until:
        event = messaging.recv_one(source)
        if event is None:
          continue
        sample = encoded(event, time.monotonic_ns(), self.wide)
        if sample is None:
          need_key = True
          continue
        captured, unit = sample
        if need_key and not UNIT.unpack_from(unit)[2]:
          continue
        if self.closed or time.monotonic() >= self.until:
          break
        need_key = not send_event(self.channel, unit, ROAD_PREFIX | self.session, captured, timeout=.12)
        if not need_key:
          self.last_sent = time.monotonic()
    except Exception:
      # Optional producer failure cannot stop publishing the regular dashboard.
      self.last_sent = 0.

  def close(self):
    self.closed = True
    self.until = 0.


def receiver_status(now):
  owner = _owner
  if (owner is None or not owner.thread.is_alive() or not owner.decoder.available()
      or not 0 <= now - owner.seen < .5):
    return 0
  return (owner.session << 1) | int(0 <= now - owner.displayed < MAX_AGE)


class RoadView:
  """One active AR session. Reassemble outside the UI; upload only a new, matched-age picture."""
  def __init__(self, session):
    global _owner
    from hud_ar_hevc import RoadDecoder
    self.session = session
    self.seen = self.displayed = -math.inf
    self.texture = self.key = self.stamp = None
    self.closed = False
    self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    try:
      self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024 * 1024)
      self.sock.bind(ROAD_ADDRESS)
      self.sock.settimeout(.1)
      self.decoder = RoadDecoder()
      self.thread = threading.Thread(target=self._receive, name='ar-road-recv', daemon=True)
      self.thread.start()
    except BaseException:
      self.sock.close()
      if hasattr(self, 'decoder'):
        self.decoder.close()
      raise
    _owner = self

  def _receive(self):
    assembly = Assembler()
    while not self.closed:
      try:
        packet = self.sock.recv(HEADER.size + CHUNK + 1)
      except TimeoutError:
        continue
      except OSError:
        return
      frame = assembly.feed(packet, time.monotonic())
      if frame is None:
        continue
      epoch, ns, data = frame
      if epoch != ROAD_PREFIX | self.session or not ns or len(data) <= UNIT.size:
        continue
      fid, sequence, independent = UNIT.unpack_from(data)
      if independent in (0, 1):
        self.decoder.submit(fid, ns * 1e-9, sequence, bool(independent), data[UNIT.size:])

  def prepare(self, snapshot, now):
    import pyray as rl
    received, record = snapshot
    sent = record['sent']
    if not self.thread.is_alive():
      raise OSError('road receiver closed')
    if not 0 <= now - received < .5 or not math.isfinite(sent):
      return None
    self.seen = now
    video = self.decoder.latest()
    if video is None:
      return None
    fid, captured, width, height, rgb = video
    # Camera can run faster than HUD snapshots. Translate EOF using the same
    # clock offset as RemoteSubMaster; never rejuvenate a held image.
    stamp = received - (sent - captured)
    key = fid, captured, width, height
    if key == self.key:
      stamp = min(self.stamp, stamp)
    if not 0 <= now - stamp <= MAX_AGE:
      return None
    if key != self.key:
      ptr = rl.ffi.cast('void *', rl.ffi.from_buffer(rgb))
      if self.texture is not None and self.key[2:] != key[2:]:
        rl.unload_texture(self.texture)
        self.texture = None
      if self.texture is None:
        tex = rl.load_texture_from_image(rl.Image(ptr, width, height, 1, rl.PixelFormat.PIXELFORMAT_UNCOMPRESSED_R8G8B8))
        if not tex.id:
          raise OSError('road texture unavailable')
        self.texture = tex
        rl.set_texture_filter(tex, rl.TextureFilter.TEXTURE_FILTER_BILINEAR)
      else:
        rl.update_texture(self.texture, ptr)
      self.key = key
    self.stamp = stamp
    self.displayed = now
    return fid, round(captured * 1e9), stamp, width, height

  def close(self):
    global _owner
    if _owner is self:
      _owner = None
    self.closed = True
    self.sock.close()
    self.decoder.close()
    if self.texture is not None:
      import pyray as rl
      rl.unload_texture(self.texture)
      self.texture = None
