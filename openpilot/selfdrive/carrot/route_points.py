"""Bounded Carrot navigation route packing."""

import ctypes

try:
  from openpilot.common.pv5_fast import bind
  _PV5_NAV_LIMIT_INDICES = bind(
    'pv5_nav_limit_indices', ctypes.c_int, ctypes.c_size_t, ctypes.c_size_t,
    ctypes.POINTER(ctypes.c_size_t), ctypes.c_size_t,
  )
except (ImportError, AttributeError):
  _PV5_NAV_LIMIT_INDICES = None


def limit_route_points(points, max_points=4096):
  if max_points <= 0:
    return []
  count = len(points)
  if count <= max_points:
    return list(points)

  if _PV5_NAV_LIMIT_INDICES is not None:
    indices = (ctypes.c_size_t * max_points)()
    selected = _PV5_NAV_LIMIT_INDICES(count, max_points, indices, max_points)
    if selected == max_points:
      return [points[indices[i]] for i in range(selected)]

  limited = []
  last_index = count - 1
  previous_index = -1
  for i in range(max_points):
    source_index = round(i * last_index / max(1, max_points - 1))
    if source_index == previous_index:
      continue
    limited.append(points[source_index])
    previous_index = source_index
  return limited
