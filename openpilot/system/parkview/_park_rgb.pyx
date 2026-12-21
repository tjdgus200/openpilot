# cython: language_level=3
# distutils: language=c++
"""Downsample a borrowed Park View frame straight to Pillow's packed RGB layout."""
from libc.stdint cimport uint8_t


cdef inline uint8_t clip(int value) noexcept nogil:
  if value < 0:
    return 0
  if value > 255:
    return 255
  return <uint8_t>value


def convert(const uint8_t[::1] data not None, int width, int height, int stride, Py_ssize_t uv_offset, int scale):
  """Use the same top-left samples, truncation and saturation as _nv12_rgb."""
  if (width < 2 or width > 8192 or width % 2 or height < 2 or height > 8192 or height % 2 or
      stride < width or stride > 32768 or scale < 1 or scale > 8192 or
      uv_offset < stride * height or uv_offset > data.shape[0] - stride * (height // 2)):
    raise ValueError("invalid NV12 planes")

  cdef int rows = (height + scale - 1) // scale
  cdef int cols = (width + scale - 1) // scale
  cdef bytearray output = bytearray(rows * cols * 3)
  cdef uint8_t[::1] rgb = output
  cdef int i, j, x, y, u, v, r, g, b, light, index
  cdef Py_ssize_t src
  # The view owns the input mapping for the duration of this synchronous call.
  # Visit each sampled chroma pair once. Odd final rows/columns are clipped.
  with nogil:
    for i in range(0, rows, 2):
      for j in range(0, cols, 2):
        src = uv_offset + (i // 2) * scale * stride + j * scale
        u = <int>data[src] - 128
        v = <int>data[src + 1] - 128
        r = <int>(1.402 * v)
        g = <int>(0.344 * u + 0.714 * v)
        b = <int>(1.772 * u)
        for y in range(i, min(i + 2, rows)):
          for x in range(j, min(j + 2, cols)):
            light = data[(y * stride + x) * scale]
            index = (y * cols + x) * 3
            rgb[index] = clip(light + r)
            rgb[index + 1] = clip(light - g)
            rgb[index + 2] = clip(light + b)
  return output
