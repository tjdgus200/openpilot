"""Decode the optional Jetson AR road feed outside the display process."""
from collections import deque
from fractions import Fraction
import math
import mmap
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time

ROAD_SIZES = frozenset({(1928, 1208), (1344, 760)})
MAX_ACCESS_UNIT = 2 * 1024 * 1024
MAX_LOCAL_AGE = 0.35
MAX_PENDING = 4
MAX_REORDER = 20

_RGB_CAPACITY = max(w * h * 3 for w, h in ROAD_SIZES)
_U32_MAX = (1 << 32) - 1
_EOF_MAX_SECONDS = ((1 << 64) - 1) / 1e9
_STARTUP_TIMEOUT = 3.0
_RETRY_DELAY = 2.0

# One request in flight. The child owns the RGB slot until it sends the
# response; the supervisor copies it before sending another request.
_REQUEST = struct.Struct('!BIddI')  # reset, frame ID, EOF seconds, arrival, size
_RESPONSE = struct.Struct('!BIddHH')  # status, frame ID, EOF seconds, arrival, width, height
_WAIT, _FRAME, _BAD = range(3)


def _read_exact(sock, size):
  result = bytearray(size)
  view = memoryview(result)
  while view:
    count = sock.recv_into(view)
    if not count:
      raise EOFError('AR decoder disconnected')
    view = view[count:]
  return result


class _Hevc:
  def __init__(self, av):
    self.av = av
    self.codec = None
    self.metadata = {}
    self.token = 0
    self.last_timestamp = -math.inf

  def decode(self, reset, frame_id, timestamp, arrived, data):
    if reset:
      self.codec = self.av.CodecContext.create('hevc', 'r')
      self.codec.thread_count = 1
      self.codec.options = {'err_detect': 'explode'}
      self.metadata.clear()
      self.token = 0
      self.last_timestamp = -math.inf
    if self.codec is None or len(self.metadata) >= MAX_REORDER:
      raise ValueError('HEVC stream needs a random-access frame')
    if not data.startswith((b'\x00\x00\x01', b'\x00\x00\x00\x01')):
      raise ValueError('HEVC Annex B start code missing')

    packet = self.av.Packet(data)
    self.token += 1
    packet.pts = self.token
    self.metadata[self.token] = frame_id, timestamp, arrived
    newest = None
    for frame in self.codec.decode(packet):
      metadata = self.metadata.pop(frame.pts, None)
      if frame.is_corrupt or metadata is None or (frame.width, frame.height) not in ROAD_SIZES:
        raise ValueError('Invalid HEVC frame')
      if metadata[1] > self.last_timestamp:
        self.last_timestamp = metadata[1]
        newest = frame, metadata
    return newest


class _LumaSharpener:
  def __init__(self, av):
    self.av = av
    self.graph = None
    self.signature = None
    self.disabled = False

  def apply(self, frame):
    if self.disabled or frame.format.name not in ('yuv420p', 'yuvj420p'):
      return frame

    time_base = frame.time_base or Fraction(1, 1000)
    signature = (frame.width, frame.height, frame.format.name, time_base)
    try:
      if signature != self.signature:
        graph = self.av.filter.Graph()
        graph.threads = 1
        source = graph.add_buffer(template=frame, time_base=time_base)
        sharpen = graph.add('unsharp', '3:3:0.2:3:3:0')
        sink = graph.add('buffersink')
        source.link_to(sharpen)
        sharpen.link_to(sink)
        graph.configure()
        self.graph, self.signature = graph, signature

      # Pull the matching frame immediately. A delayed or mismatched result
      # must never be paired with the current frame's capture metadata.
      self.graph.push(frame)
      result = self.graph.pull()
      if (result.pts != frame.pts or result.width != frame.width
          or result.height != frame.height or result.format.name != frame.format.name):
        raise ValueError('Unexpected AR sharpen result')
      return result
    except Exception:
      # Optional enhancement: continue decoding on PyAV/filter failures.
      self.graph = None
      self.disabled = True
      return frame


def _serve(memory_fd, socket_fd):
  # The service may already have elevated priority for smooth rendering.
  os.nice(max(0, 15 - os.nice(0)))
  import av

  av.CodecContext.create('hevc', 'r').open()
  decoder = _Hevc(av)
  sharpener = _LumaSharpener(av)
  with mmap.mmap(memory_fd, _RGB_CAPACITY) as pixels, socket.socket(fileno=socket_fd) as channel:
    channel.sendall(b'\x01')
    while True:
      try:
        reset, frame_id, timestamp, arrived, size = _REQUEST.unpack(_read_exact(channel, _REQUEST.size))
        if not 0 < size <= MAX_ACCESS_UNIT:
          return
        data = _read_exact(channel, size)
      except EOFError:
        return
      try:
        decoded = decoder.decode(reset, frame_id, timestamp, arrived, data)
        if decoded is None:
          reply = _RESPONSE.pack(_WAIT, 0, 0., 0., 0, 0)
        else:
          frame, metadata = decoded
          width, height = frame.width, frame.height
          rgb = sharpener.apply(frame).to_ndarray(format='rgb24')
          if rgb.shape != (height, width, 3) or rgb.nbytes != width * height * 3:
            raise ValueError('Invalid HEVC RGB result')
          if not rgb.flags.c_contiguous:
            rgb = rgb.copy(order='C')
          pixels[:rgb.nbytes] = memoryview(rgb).cast('B')
          reply = _RESPONSE.pack(_FRAME, *metadata, width, height)
      except Exception:
        decoder = _Hevc(av)
        reply = _RESPONSE.pack(_BAD, 0, 0., 0., 0, 0)
      channel.sendall(reply)


class RoadDecoder:
  """Submit in stream order; poll the newest locally fresh (ID, EOF, W, H, RGB)."""

  def __init__(self):
    self._changed = threading.Condition()
    self._queue = deque()
    self._generation = 0
    self._last_sequence = None
    self._last_arrival = -math.inf
    self._need_key = True
    self._closed = False
    self._available = False
    self._ready = None
    self._thread = threading.Thread(target=self._supervise, name='road-hevc-supervisor', daemon=True)
    self._thread.start()

  def _invalidate_locked(self):
    self._generation += 1
    self._queue.clear()
    self._ready = None
    self._need_key = True

  def invalidate(self):
    """Discard buffered work and wait for a keyframe of the current connection."""
    with self._changed:
      self._last_sequence = None
      self._last_arrival = -math.inf
      self._invalidate_locked()

  def submit(self, frame_id: int, timestamp: float, sequence: int, keyframe: bool, data: bytes):
    if (type(frame_id) is not int or not 0 <= frame_id <= _U32_MAX
        or type(sequence) is not int or not 0 <= sequence <= _U32_MAX
        or type(timestamp) not in (int, float) or not 0 < timestamp <= _EOF_MAX_SECONDS
        or type(keyframe) is not bool or type(data) is not bytes or not 0 < len(data) <= MAX_ACCESS_UNIT):
      self.invalidate()
      return

    now = time.monotonic()
    with self._changed:
      if self._closed:
        return
      if now - self._last_arrival > MAX_LOCAL_AGE:
        self._last_sequence = None
        self._invalidate_locked()
      if self._last_sequence is not None:
        delta = (sequence - self._last_sequence) & _U32_MAX
        if delta != 1:
          self._invalidate_locked()
          if delta == 0 or delta >= 1 << 31:
            return
      self._last_sequence, self._last_arrival = sequence, now

      if len(self._queue) >= MAX_PENDING:
        self._invalidate_locked()
      if self._need_key and not keyframe:
        return
      self._queue.append((self._generation, self._need_key, frame_id, timestamp, now, data))
      self._need_key = False
      self._changed.notify()

  def available(self) -> bool:
    """Whether the decoder child completed startup and is ready for input."""
    return self._available

  def latest(self):
    result = self._ready
    return result[1] if result is not None and time.monotonic() - result[0] <= MAX_LOCAL_AGE else None

  def close(self):
    with self._changed:
      self._closed = True
      self._available = False
      self._invalidate_locked()
      self._changed.notify_all()

  def _supervise(self):
    while not self._closed:
      try:
        self._run_process()
      except (OSError, EOFError, ValueError, RuntimeError, subprocess.SubprocessError):
        pass
      with self._changed:
        self._available = False
        self._invalidate_locked()
        self._changed.wait_for(lambda: self._closed, timeout=_RETRY_DELAY)

  def _run_process(self):
    with tempfile.TemporaryFile(dir='/dev/shm') as memory:
      memory.truncate(_RGB_CAPACITY)
      with mmap.mmap(memory.fileno(), _RGB_CAPACITY) as pixels:
        channel, child = socket.socketpair()
        with channel, child:
          # On Linux this changes only the supervisor thread. The child then
          # starts with ordinary scheduling even if the renderer uses realtime.
          policy = os.sched_getscheduler(0)
          reset_on_fork = policy & getattr(os, 'SCHED_RESET_ON_FORK', 0)
          if policy != (os.SCHED_OTHER | reset_on_fork):
            os.sched_setscheduler(0, os.SCHED_OTHER | reset_on_fork, os.sched_param(0))
          inherited = memory.fileno(), child.fileno()
          process = subprocess.Popen(
            [sys.executable, '-B', str(Path(__file__).resolve()), *(str(fd) for fd in inherited)],
            pass_fds=inherited, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
          )
          child.close()
          try:
            channel.settimeout(_STARTUP_TIMEOUT)
            if _read_exact(channel, 1) != b'\x01':
              return
            with self._changed:
              if self._closed:
                return
              self._available = True
            self._transfer(process, channel, pixels)
          finally:
            with self._changed:
              self._available = False
              self._ready = None
            if process.poll() is None:
              process.kill()
            process.wait(timeout=1)

  def _transfer(self, process, channel, pixels):
    while process.poll() is None:
      with self._changed:
        self._changed.wait_for(lambda: self._closed or self._queue, timeout=MAX_LOCAL_AGE)
        if self._closed:
          return
        if not self._queue:
          continue
        generation, reset, frame_id, timestamp, arrived, data = self._queue.popleft()

      remaining = MAX_LOCAL_AGE - (time.monotonic() - arrived)
      if remaining <= 0:
        self._reject(generation)
        continue
      channel.settimeout(remaining)
      channel.sendall(_REQUEST.pack(reset, frame_id, timestamp, arrived, len(data)))
      channel.sendall(data)
      status, frame_id, timestamp, arrived, width, height = _RESPONSE.unpack(_read_exact(channel, _RESPONSE.size))
      if status == _WAIT:
        continue
      if status != _FRAME or (width, height) not in ROAD_SIZES or time.monotonic() - arrived > MAX_LOCAL_AGE:
        self._reject(generation)
        continue
      result = frame_id, timestamp, width, height, pixels[:width * height * 3]
      with self._changed:
        if self._generation == generation:
          self._ready = arrived, result

  def _reject(self, generation):
    with self._changed:
      if self._generation == generation:
        self._invalidate_locked()


if __name__ == '__main__':
  _serve(int(sys.argv[1]), int(sys.argv[2]))
