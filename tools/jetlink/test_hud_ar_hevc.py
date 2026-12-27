import importlib.util
import os
import re
import shutil
import subprocess
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import hud_ar_hevc as hevc


START = b'\x00\x00\x01\x26'


class DecoderQueueTest(unittest.TestCase):
  def setUp(self):
    with patch.object(hevc.RoadDecoder, '_supervise'):
      self.decoder = hevc.RoadDecoder()
    self.addCleanup(self.decoder.close)

  def submit(self, sequence, keyframe=False, data=START):
    self.decoder.submit(123, 10.125, sequence, keyframe, data)

  def test_gap_wrap_reorder_and_resync(self):
    self.submit(4294967294)
    self.assertFalse(self.decoder._queue)
    self.submit(4294967295, True)
    self.submit(0)
    self.assertEqual([item[1] for item in self.decoder._queue], [True, False])
    self.submit(2)
    self.assertFalse(self.decoder._queue)
    self.submit(1, True)
    self.assertFalse(self.decoder._queue)
    self.submit(5, True)
    self.assertEqual([item[1] for item in self.decoder._queue], [True])
    self.submit(5)
    self.assertFalse(self.decoder._queue)

  def test_overflow_invalid_input_and_stream_reset(self):
    for sequence in range(hevc.MAX_PENDING):
      self.submit(sequence, sequence == 0)
    self.assertEqual(len(self.decoder._queue), hevc.MAX_PENDING)
    self.submit(hevc.MAX_PENDING)
    self.assertFalse(self.decoder._queue)
    self.submit(hevc.MAX_PENDING + 1, True)
    self.submit(hevc.MAX_PENDING + 2, data=b'')
    self.assertFalse(self.decoder._queue)
    self.decoder.invalidate()
    self.submit(1, True)
    self.assertEqual(len(self.decoder._queue), 1)
    self.decoder.close()
    self.submit(2, True)
    self.assertFalse(self.decoder._queue)

  def test_repeated_reads_and_expiry_use_original_arrival(self):
    frame = (123, 10.125, 1928, 1208, b'rgb')
    self.decoder._ready = (100., frame)
    with patch.object(hevc.time, 'monotonic', return_value=100.2):
      self.assertIs(self.decoder.latest(), frame)
      self.assertIs(self.decoder.latest(), frame)
    with patch.object(hevc.time, 'monotonic', return_value=100.4):
      self.assertIsNone(self.decoder.latest())
    self.decoder.invalidate()
    self.assertIsNone(self.decoder._ready)

  def test_capture_identity_follows_codec_pts(self):
    output = iter(([], [SimpleNamespace(pts=1, is_corrupt=False, width=1928, height=1208)],
                       [SimpleNamespace(pts=2, is_corrupt=False, width=1928, height=1208)]))
    codec = SimpleNamespace(decode=lambda packet: next(output))
    av = SimpleNamespace(Packet=lambda data: SimpleNamespace(), CodecContext=SimpleNamespace(create=lambda *args: codec))
    decoder = hevc._Hevc(av)
    self.assertIsNone(decoder.decode(True, 123, 10.125, 100., START))
    self.assertEqual(decoder.decode(False, 128, 10.175, 100.05, START)[1], (123, 10.125, 100.))
    self.assertEqual(decoder.decode(False, 130, 10.225, 100.1, START)[1], (128, 10.175, 100.05))


  def test_worker_availability_clears_during_retry(self):
    handshook, fail, retried = (threading.Event() for _ in range(3))
    calls = []

    def run_process(decoder):
      calls.append(decoder)
      if len(calls) == 1:
        with decoder._changed:
          decoder._available = True
        handshook.set()
        fail.wait(timeout=2)
        raise EOFError('injected process failure')
      retried.set()
      with decoder._changed:
        decoder._changed.wait_for(lambda: decoder._closed, timeout=2)

    with patch.object(hevc.RoadDecoder, '_run_process', run_process), patch.object(hevc, '_RETRY_DELAY', .01):
      decoder = hevc.RoadDecoder()
      try:
        self.assertTrue(handshook.wait(timeout=2))
        self.assertTrue(decoder.available())
        fail.set()
        self.assertTrue(retried.wait(timeout=2))
        self.assertEqual(calls, [decoder, decoder])
        self.assertFalse(decoder.available())
        self.assertIsNone(decoder.latest())
      finally:
        decoder.close()
        decoder._thread.join(timeout=2)
      self.assertFalse(decoder._thread.is_alive())

  def test_not_available_without_child(self):
    self.assertFalse(self.decoder.available())


class LumaSharpenerTest(unittest.TestCase):
  def frame(self):
    return SimpleNamespace(width=1344, height=760, pts=1, format=SimpleNamespace(name='yuv420p'), time_base=None)

  def test_missing_api_or_filter_returns_original(self):
    unconfigured_graph = Mock()
    unconfigured_graph.add.side_effect = ValueError('unsharp unavailable')
    for av in (SimpleNamespace(), SimpleNamespace(filter=SimpleNamespace(Graph=lambda: unconfigured_graph))):
      with self.subTest(av=av):
        sharpener = hevc._LumaSharpener(av)
        frame = self.frame()
        self.assertIs(sharpener.apply(frame), frame)
        self.assertTrue(sharpener.disabled)
        self.assertIs(sharpener.apply(frame), frame)
    unconfigured_graph.add.assert_called_once()

  def test_delayed_or_mismatched_result_returns_original(self):
    for reason in ('delayed', 'mismatch'):
      with self.subTest(reason=reason):
        frame = self.frame()
        graph = Mock()
        if reason == 'delayed':
          graph.pull.side_effect = BlockingIOError
        else:
          graph.pull.return_value = SimpleNamespace(pts=frame.pts - 1)
        factory = Mock(return_value=graph)
        sharpener = hevc._LumaSharpener(SimpleNamespace(filter=SimpleNamespace(Graph=factory)))
        self.assertIs(sharpener.apply(frame), frame)
        self.assertIs(sharpener.apply(frame), frame)
        factory.assert_called_once()
        self.assertEqual(graph.threads, 1)
        graph.push.assert_called_once_with(frame)
        graph.pull.assert_called_once()

  @unittest.skipUnless(importlib.util.find_spec('av'), 'PyAV unavailable')
  def test_native_luma_contrast_chroma_and_immediate_output(self):
    import av
    import numpy as np

    if not hasattr(av.filter.Graph(), 'threads') or 'unsharp' not in av.filter.filters_available:
      self.skipTest('Single-threaded unsharp unavailable')

    sharpener = hevc._LumaSharpener(av)
    for pts, width in enumerate((64, 64, 96, 96), start=1):
      height = 48
      pivot = width // 2
      packed = np.empty((height * 3 // 2, width), dtype=np.uint8)
      packed[:height, :pivot] = 40 + pts
      packed[:height, pivot:] = 96 + pts
      packed[height:] = np.arange(width, dtype=np.uint8) + 64
      frame = av.VideoFrame.from_ndarray(packed, format='yuv420p')
      frame.pts = pts

      result = sharpener.apply(frame)
      self.assertIsNot(result, frame)
      self.assertEqual((result.pts, result.width, result.height, result.format.name), (pts, width, height, 'yuv420p'))
      sharpened = result.to_ndarray()
      np.testing.assert_array_equal(frame.to_ndarray(), packed)
      np.testing.assert_array_equal(sharpened[height:], packed[height:])
      np.testing.assert_array_equal(sharpened[:height, :pivot - 1], packed[:height, :pivot - 1])
      np.testing.assert_array_equal(sharpened[:height, pivot + 1:], packed[:height, pivot + 1:])

      darker, brighter = (int(sharpened[height // 2, x]) for x in (pivot - 1, pivot))
      self.assertIn(packed[height // 2, pivot - 1] - darker, range(1, 6))
      self.assertIn(brighter - packed[height // 2, pivot], range(1, 6))


def _annex_b_frames(width, height):
  ffmpeg = shutil.which('ffmpeg')
  if not ffmpeg:
    raise unittest.SkipTest('FFmpeg unavailable for synthetic HEVC fixture')
  command = [
    ffmpeg, '-v', 'error', '-f', 'lavfi', '-i', f'color=red:s={width}x{height}:r=20',
    '-frames:v', '4', '-pix_fmt', 'yuv420p', '-c:v', 'libx265', '-preset', 'ultrafast', '-tune', 'zerolatency',
    '-x265-params', 'log-level=error:pools=none:frame-threads=1:keyint=3:scenecut=0:bframes=0:repeat-headers=1:aud=1',
    '-f', 'hevc', 'pipe:1',
  ]
  encoded = subprocess.run(command, capture_output=True, check=True, timeout=15).stdout
  return re.split(rb'(?=\x00\x00\x00\x01\x46\x01)', encoded)[1:]


class RealHevcTest(unittest.TestCase):
  def test_synthetic_fixture(self):
    for size in hevc.ROAD_SIZES:
      with self.subTest(size=size):
        self.assertEqual(len(_annex_b_frames(*size)), 4)

  @unittest.skipUnless(importlib.util.find_spec('av'), 'PyAV unavailable')
  def test_decode_both_native_sizes(self):
    import av

    for size in hevc.ROAD_SIZES:
      with self.subTest(size=size):
        decoder = hevc._Hevc(av)
        for number, data in enumerate(_annex_b_frames(*size)):
          frame, meta = decoder.decode(number == 0, 200 + number, 10.125 + number, 100. + number, data)
          self.assertEqual(meta, (200 + number, 10.125 + number, 100. + number))
          self.assertEqual((frame.width, frame.height), size)
          self.assertEqual(frame.to_ndarray(format='rgb24').shape, (size[1], size[0], 3))

  @unittest.skipUnless(os.path.isdir('/dev/shm') and importlib.util.find_spec('av'), 'Jetson-style Linux/PyAV unavailable')
  def test_subprocess_ready_gap_corruption_recovery_and_close(self):
    data = _annex_b_frames(1344, 760)
    ready = threading.Event()
    transfer = hevc.RoadDecoder._transfer

    def observe_transfer(decoder, *args):
      ready.set()
      transfer(decoder, *args)

    def wait_sample(decoder):
      deadline = time.monotonic() + hevc.MAX_LOCAL_AGE
      while time.monotonic() < deadline:
        result = decoder.latest()
        if result is not None:
          return result
        time.sleep(.005)
      self.fail('No locally fresh decoder output')

    with patch.object(hevc.RoadDecoder, '_transfer', observe_transfer):
      decoder = hevc.RoadDecoder()
      self.addCleanup(decoder.close)
      self.assertTrue(ready.wait(timeout=5))
      self.assertTrue(decoder.available())

      decoder.submit(10, 100.125, 1, True, data[0])
      sample = wait_sample(decoder)
      self.assertEqual(sample[:4], (10, 100.125, 1344, 760))
      self.assertEqual(len(sample[4]), 1344 * 760 * 3)
      self.assertGreater(sample[4][0], 200)
      self.assertLess(sample[4][1], 50)
      self.assertIs(decoder.latest(), sample)
      decoder.submit(12, 100.225, 3, False, data[2])
      self.assertIsNone(decoder.latest())

      decoder.submit(13, 100.275, 4, True, data[3])
      self.assertEqual(wait_sample(decoder)[:2], (13, 100.275))
      decoder.submit(14, 100.325, 5, False, b'invalid HEVC')
      deadline = time.monotonic() + .25
      while not decoder._need_key and time.monotonic() < deadline:
        time.sleep(.005)
      self.assertTrue(decoder._need_key)
      self.assertTrue(decoder.available())
      self.assertIsNone(decoder.latest())
      decoder.submit(15, 100.375, 6, True, data[0])
      self.assertEqual(wait_sample(decoder)[:2], (15, 100.375))
      decoder.close()
      self.assertFalse(decoder.available())
      self.assertIsNone(decoder.latest())
      decoder._thread.join(timeout=2)
      self.assertFalse(decoder._thread.is_alive())
