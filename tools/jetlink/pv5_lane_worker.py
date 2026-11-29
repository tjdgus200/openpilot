"""One nonblocking, sampled, same-frame input slot per Jetson shadow session."""
import queue
import threading
import time

import numpy as np

from pv5_color_lane import UNKNOWN, classify_boundaries

PROCESS_SLOT = threading.Lock()
SAMPLE_NS = 250_000_000
RESULT_TTL_NS = 300_000_000
# A disabled toggle and a quiet turn signal both cease offering frames.
IDLE_RELEASE_S = 5.
# If the current response already consumed most of a driving period, skip.
MAX_ADMISSION_NS = 35_000_000


class LaneReview:
  def __init__(self, predictor_factory, clock=time.monotonic_ns):
    self.factory, self.clock = predictor_factory, clock
    self.side, self.generation = 0, 0
    self.color_mode = False
    self.visible = 0
    self.result = None
    self.display_timing = None
    self.next_sample = 0
    self.last_frame = None
    self.mail = queue.Queue(maxsize=1)
    self.slot = threading.Lock()
    self.stop = threading.Event()
    self.ready = threading.Event()
    self.thread = None
    self.failed = False

  def invalidate(self):
    # A worker can complete an earlier direction after an off/on transition.
    self.generation += 1
    self.side = 0
    self.visible = 0
    self.color_mode = False
    self.result = self.last_frame = None

  def set_side(self, value, frame):
    self._set_request(value if value in (1, 2) else 0, frame, False)

  def set_color_side(self, value, frame):
    self._set_request(value if value in (1, 2, 3) else 0, frame, True)

  def _set_request(self, value, frame, color_mode):
    if self.side != value or self.color_mode != color_mode or (self.last_frame is not None and frame <= self.last_frame):
      self.invalidate()
    self.last_frame = frame
    self.side = value
    self.color_mode = color_mode

  def latest(self):
    return self._latest() if not self.color_mode else None

  def latest_color(self):
    return self._latest() if self.color_mode else None

  def latest_display_timing(self, since):
    # The HUD samples at 1 Hz. Only its GPU timing gets a longer display lifetime.
    sample = self.display_timing
    if sample is not None:
      generation, started, finished, gpu_ms = sample
      if generation == self.generation and since <= started <= finished and 0 <= time.perf_counter() - finished < 2.:
        return finished, gpu_ms
    return None

  def _latest(self):
    entry = self.result
    if entry is None:
      return None
    generation, stamp, row = entry
    return row if (generation == self.generation and 0 <= self.clock() - stamp < RESULT_TTL_NS) else None

  def offer(self, frame, stamp, warped, slices, output, valid):
    if not valid:
      self.invalidate()
      return
    if not self.side or self.last_frame != frame or self.stop.is_set() or self.failed:
      return
    try:
      logits = output[slices['lane_lines_prob']]
      if logits.shape != (8,):
        raise ValueError('Unsupported lane confidence layout')
      sides = (1, 2) if self.side == 3 else (self.side,)
      visible = sum(side for side in sides if np.isfinite(logits[2 * side + 1]) and logits[2 * side + 1] >= 0.)
      if not visible:
        self.invalidate()
        return
      if visible != self.visible:
        # No cached/in-flight classification may survive loss of its source line.
        self.visible = visible
        self.generation += 1
        self.result = None
    except (KeyError, IndexError, ValueError, TypeError):
      self.invalidate()
      return
    now = self.clock()
    if now < self.next_sample or not 0 <= now - stamp < MAX_ADMISSION_NS:
      return
    self.next_sample = now + SAMPLE_NS
    if self.thread is None or not self.thread.is_alive():
      if PROCESS_SLOT.acquire(blocking=False):
        try:
          self.thread = threading.Thread(target=self._work, name='pv5-lane-review', daemon=True)
          self.thread.start()
        except Exception:
          self.failed = True
          PROCESS_SLOT.release()
      return
    if not self.ready.is_set() or not self.slot.acquire(blocking=False):
      return
    if not self.ready.is_set():
      self.slot.release()
      return
    try:
      if warped.shape != (2, 6, 128, 256) or warped.dtype != np.uint8:
        raise ValueError('Unsupported road warp')
      rows = output[slices['lane_lines']]
      if rows.shape != (528,):
        raise ValueError('Unsupported lane geometry')
      # The first half is mu in the driving model MDN layout, as in Parser.parse_mdn.
      lines = rows[:264].reshape(4, 33, 2)
      boundaries = [(side, lines[side].copy(), 1. / (1. + np.exp(-np.clip(logits[2 * side + 1], -11., 11.))))
                    for side in sides if visible & side]
      # The transport may reuse its storage after this callback. Own exactly
      # all six planes of the road camera, including chroma, for this frame.
      road = bytes(memoryview(warped[0]).cast('B'))
      self.mail.put_nowait((self.generation, self.side, self.color_mode, frame, stamp, road, boundaries))
    except Exception:
      self.result = None
      self.display_timing = None
      self.slot.release()

  def close(self):
    self.stop.set()
    self.invalidate()
    try:
      self.mail.put_nowait(None)
    except queue.Full:
      pass

  def _work(self):
    predictor = None
    try:
      predictor = self.factory()
      self.ready.set()
      while not self.stop.is_set():
        try:
          job = self.mail.get(timeout=IDLE_RELEASE_S)
        except queue.Empty:
          # Serialize retirement with an offer that may already own the input slot.
          if self.slot.acquire(blocking=False):
            self.ready.clear()
            self.slot.release()
            break
          continue
        if job is None:
          break
        generation, side, color_mode, frame, stamp, road, boundaries = job
        try:
          if generation != self.generation or self.clock() - stamp >= RESULT_TTL_NS:
            continue
          row = None
          started = time.perf_counter()
          results = classify_boundaries(road, boundaries, predictor)
          # Empty targets skip the GPU and leave the predictor's previous value intact.
          gpu_ms = getattr(predictor, 'gpu_ms', None) if results else None
          valid_ms = (isinstance(gpu_ms, (int, float)) and not isinstance(gpu_ms, bool)
                      and 0 < gpu_ms < RESULT_TTL_NS / 1e6)
          if color_mode:
            if valid_ms:
              left, lc = results.get(1, UNKNOWN)
              right, rc = results.get(2, UNKNOWN)
              row = frame, side, left, right, lc, rc, gpu_ms
          else:
            marking, confidence = results.get(side, UNKNOWN)
            # Codes 0 and 1 are reserved for results from the older grayscale model.
            kind = marking + 1 if 1 <= marking <= 10 else -1
            row = frame, side, kind, confidence
          if generation == self.generation and 0 <= self.clock() - stamp < RESULT_TTL_NS:
            self.result = (generation, stamp, row) if row is not None else None
            self.display_timing = (generation, started, time.perf_counter(), gpu_ms) if valid_ms else None
        finally:
          self.slot.release()
    except Exception:
      self.failed = True
      self.result = None
      self.display_timing = None
    finally:
      self.ready.clear()
      try:
        if predictor is not None:
          predictor.close()
      finally:
        PROCESS_SLOT.release()
