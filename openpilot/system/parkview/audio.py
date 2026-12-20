"""Bounded, live-only microphone chunks for the authenticated Park viewer."""
from __future__ import annotations

from collections import deque
import threading
import time
from typing import Callable

SAMPLE_RATE = 16_000
SAMPLE_BUFFER = 800  # micd.SAMPLE_BUFFER, 50 ms at SAMPLE_RATE.
MAX_AUDIO_AGE_NS = 250_000_000
MAX_CHUNK_BYTES = SAMPLE_BUFFER * 2


def _micd_socket():
  from openpilot.cereal import messaging
  return messaging.sub_sock("rawAudioData", conflate=True)


def _latest_message(sock):
  from openpilot.cereal import messaging
  return messaging.recv_sock(sock)


class MicdAudioReader:
  """Read only the latest micd packet; one conflated subscription, no sample ring."""
  def __init__(self, socket_factory: Callable = _micd_socket,
               read_message: Callable = _latest_message, clock_ns=time.monotonic_ns):
    self._read_message, self._clock_ns = read_message, clock_ns
    self._sock = socket_factory()
    self._after_ns = clock_ns()

  def activate(self, now_ns: int | None = None) -> None:
    # Drop any conflated packet buffered before the listener became active.
    self._after_ns = self._clock_ns() if now_ns is None else now_ns

  def read(self) -> bytes | None:
    if self._sock is None:
      return None
    message = self._read_message(self._sock)
    if message is None or not getattr(message, "valid", False):
      return None
    now = self._clock_ns()
    stamp = int(getattr(message, "logMonoTime", 0))
    audio = message.rawAudioData
    raw = audio.data
    size = len(raw)
    if (stamp <= self._after_ns or now < stamp or now - stamp >= MAX_AUDIO_AGE_NS
        or int(audio.sampleRate) != SAMPLE_RATE or not 0 < size <= MAX_CHUNK_BYTES or size % 2):
      return None
    return bytes(raw)

  def close(self) -> None:
    # SubSocket has no explicit close method. Drop this single retained socket;
    # the Viewer reuses it for later parked views to avoid reader-slot churn.
    self._sock = None


class SoundDeviceAudioReader:
  """Capture bounded PCM16 chunks from micd's default PortAudio input device."""
  def __init__(self, input_stream_factory: Callable | None = None, clock_ns=time.monotonic_ns):
    import numpy as np

    self._np = np
    self._clock_ns = clock_ns
    self._lock = threading.Lock()
    self._chunks = deque(maxlen=2)
    self._error = False
    self._closed = False
    self._after_ns = clock_ns()
    if input_stream_factory is None:
      import sounddevice as sd
      input_stream_factory = sd.InputStream
    # Keep the same default device and capture geometry as system/micd.py.
    self.stream = input_stream_factory(channels=1, samplerate=SAMPLE_RATE,
                                       callback=self._callback, blocksize=SAMPLE_BUFFER)
    try:
      self.stream.start()
    except BaseException:
      self._closed = True
      try:
        self.stream.stop()
      except Exception:
        pass
      try:
        self.stream.close()
      except Exception:
        pass
      raise

  def _callback(self, indata, frames, _time_info, status):
    if status or frames <= 0 or frames > SAMPLE_BUFFER:
      with self._lock:
        self._error = True
      return
    pcm = (indata[:, 0] * 32767).astype(self._np.int16).tobytes()
    if not pcm or len(pcm) > MAX_CHUNK_BYTES or len(pcm) % 2:
      with self._lock:
        self._error = True
      return
    with self._lock:
      if not self._closed:
        self._chunks.append((self._clock_ns(), pcm))

  def activate(self, now_ns: int | None = None) -> None:
    with self._lock:
      self._after_ns = self._clock_ns() if now_ns is None else now_ns
      self._chunks.clear()
      self._error = False

  def read(self) -> bytes | None:
    with self._lock:
      if self._error:
        raise RuntimeError("microphone input stream reported an error")
      if not self._chunks:
        return None
      stamp, data = self._chunks.pop()
      self._chunks.clear()
      after = self._after_ns
    now = self._clock_ns()
    if stamp <= after or now < stamp or now - stamp >= MAX_AUDIO_AGE_NS:
      return None
    return data

  def close(self) -> None:
    with self._lock:
      if self._closed:
        return
      self._closed = True
      self._chunks.clear()
    try:
      self.stream.stop()
    finally:
      self.stream.close()


def reader_for_mode(mode: str):
  if mode == "parked":
    return MicdAudioReader()
  if mode == "low_power":
    return SoundDeviceAudioReader()
  raise ValueError("microphone is unavailable outside a qualified parked view")
