"""Byte parity, bounds, and allocation lifetime for the optional Park View converter."""
from types import SimpleNamespace

import pytest

from openpilot.system.parkview import camera

native = pytest.importorskip("openpilot.system.parkview._park_rgb")
np = pytest.importorskip("numpy")


@pytest.mark.parametrize("w,h,scale", [(2, 2, 1), (1920, 1080, 2), (1928, 1208, 3), (2560, 1440, 4),
                                       (642, 404, 3), (18, 2, 16)])
def test_native_image_matches_banded_yuv(w, h, scale):
  stride, offset = w + 32, (w + 32) * (h + 6)
  frame = np.random.default_rng(42).integers(0, 256, offset + stride * h // 2, dtype=np.uint8)
  y = frame[:stride * h].reshape(h, stride)[:, :w]
  uv = frame[offset:].reshape(h // 2, stride)[:, :w]
  expected = camera._nv12_rgb(y, uv, scale)
  data = memoryview(frame).toreadonly()
  assert native.convert(data, w, h, stride, offset, scale) == expected.tobytes()
  with camera._park_image(SimpleNamespace(data=data, uv_offset=offset), w, h, stride, scale) as image:
    frame[:] = 0  # the source mapping can be reused immediately after conversion
    assert image.mode == "RGB"
    assert image.tobytes() == expected.tobytes()


def test_every_chroma_pair():
  y = np.full((512, 512), 127, np.uint8)
  uv = np.empty((256, 512), np.uint8)
  uv[:, 0::2] = np.arange(256)
  uv[:, 1::2] = np.arange(256)[:, None]
  assert native.convert(y.tobytes() + uv.tobytes(), 512, 512, 512, y.size, 1) == camera._nv12_rgb(y, uv, 1).tobytes()


@pytest.mark.parametrize("w,h,stride,off,scale", [(2, 2, 2, 5, 1), (2, 2, 2, 3, 1), (2, 2, 1, 4, 1),
                                                 (2, 2, 2, 4, 0), (1, 2, 2, 4, 1), (2, 1, 2, 4, 1),
                                                 (2, 2, 2, -1, 1), (2, 2, 2, 2**61, 1)])
def test_malformed_nv12_rejected(w, h, stride, off, scale):
  with pytest.raises(ValueError):
    native.convert(bytes(6), w, h, stride, off, scale)
