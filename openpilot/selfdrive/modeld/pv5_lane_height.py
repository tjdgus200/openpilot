"""Small pure-NumPy camera-origin height correction for lane geometry."""

from __future__ import annotations

import numpy as np


def scale_lane_geometry(lanes: np.ndarray, edges: np.ndarray, x: np.ndarray) -> tuple[np.ndarray, np.ndarray, bool]:
  """Scale y,z using a bounded camera-origin height estimate.

  ``lanes`` is (4, N, 2), ``edges`` is (2, N, 2), with final axis (y,z);
  ``x`` is the shared (N,) forward-distance grid. Inner lane z at x=0
  estimates camera height. Invalid shapes/data return the original objects.
  The third result identifies valid geometry, including unit scale.
  Inputs are never mutated. Samples are linearly reprojected as
  k*y(X/k), k*z(X/k), with endpoint clamping.
  """
  try:
    a = np.asarray(lanes)
    b = np.asarray(edges)
    grid = np.asarray(x)
    if a.ndim != 3 or a.shape[0] != 4 or a.shape[2] != 2:
      return lanes, edges, False
    n = a.shape[1]
    if n < 2 or b.shape != (2, n, 2) or grid.shape != (n,):
      return lanes, edges, False
    if not (np.issubdtype(a.dtype, np.number) and not np.issubdtype(a.dtype, np.complexfloating)
            and np.issubdtype(b.dtype, np.number) and not np.issubdtype(b.dtype, np.complexfloating)
            and np.issubdtype(grid.dtype, np.number) and not np.issubdtype(grid.dtype, np.complexfloating)):
      return lanes, edges, False
    if not (np.isfinite(a).all() and np.isfinite(b).all() and np.isfinite(grid).all()):
      return lanes, edges, False
    if grid[0] != 0 or np.any(np.diff(grid) <= 0):
      return lanes, edges, False
    zl, zr = float(a[1, 0, 1]), float(a[2, 0, 1])
    if not (0.9 <= zl <= 2.2 and 0.9 <= zr <= 2.2):
      return lanes, edges, False
    k = float(np.clip(1.68 / ((zl + zr) * 0.5), 1.0, 1.5))
    if k == 1.0:
      return lanes, edges, True

    source_x = np.clip(grid / k, grid[0], grid[-1])
    out_lanes = np.empty(a.shape, dtype=np.result_type(a.dtype, np.float64))
    out_edges = np.empty(b.shape, dtype=np.result_type(b.dtype, np.float64))
    for src, dst in ((a, out_lanes), (b, out_edges)):
      for line in range(src.shape[0]):
        dst[line, :, 0] = k * np.interp(source_x, grid, src[line, :, 0])
        dst[line, :, 1] = k * np.interp(source_x, grid, src[line, :, 1])
    f32_limit = np.finfo(np.float32).max
    if not (np.isfinite(out_lanes).all() and np.isfinite(out_edges).all()
            and np.max(np.abs(out_lanes)) <= f32_limit and np.max(np.abs(out_edges)) <= f32_limit):
      return lanes, edges, False
    return out_lanes, out_edges, True
  except (TypeError, ValueError, OverflowError):
    return lanes, edges, False
