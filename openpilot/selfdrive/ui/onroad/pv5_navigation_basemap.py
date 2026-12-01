"""Render a georeferenced road layer from Carrot's existing local PMTiles cache."""
from dataclasses import dataclass
import math
from pathlib import Path
import struct
import zlib

import numpy as np

from openpilot.selfdrive.navigation.pmtiles import PMTiles
from openpilot.selfdrive.navigation.renderer import MapRenderer, _native_draw_segments, draw_segments

RASTER_HEIGHT = 320
PADDING = 40
MAX_RANGE_BYTES = 1024 * 1024
MAX_VISIBLE_TILES = 32
ROAD_COLOR = (100, 112, 122)


class CachedRanges:
  """Compatible with the existing PMTiles reader, with disk as the only source."""
  def __init__(self, directory: Path):
    self.directory = directory
    self.version = self.read_version()
    _, size = self.version.rsplit(maxsplit=1)
    self.size = int(size)

  def read_version(self):
    with (self.directory / "version").open("rt", encoding="ascii") as file:
      return file.read(256)

  def read(self, offset, length):
    if length > MAX_RANGE_BYTES:
      raise ValueError("Cached map range exceeds size bound")
    with (self.directory / f"{offset}-{length}").open("rb") as file:
      return file.read(length + 1)

  def close(self):
    pass


@dataclass(frozen=True)
class RoadLayer:
  pixels: np.ndarray
  origin: tuple[float, float]
  scale: float
  anchor: tuple[float, float]


class CachedBasemap:
  """Used by a single background worker. Never opens a network session."""
  def __init__(self, directory=None, *, rasterize=None):
    self.directory = directory
    self.renderer = None
    self.rasterize = rasterize if rasterize is not None else draw_segments if _native_draw_segments is not None else None

  def close(self):
    renderer, self.renderer = self.renderer, None
    if renderer is not None:
      renderer.roads.cache_clear()
      renderer._tiles, renderer._merged = (), None
      renderer.archive.close()

  def render(self, origin, world_scale, aspect):
    if self.rasterize is None:
      return None
    try:
      if self.directory is None:
        from openpilot.system.hardware import PC
        from openpilot.system.hardware.hw import Paths
        self.directory = Path(Paths.comma_home() if PC else "/data") / "navigation" / "tiles"
      # Do not create or modify mapsd's cache. Re-read archive identity before
      # and after each raster to reject tiles crossing an archive replacement.
      source = CachedRanges(self.directory)
      if self.renderer is None or self.renderer.archive.source.version != source.version:
        self.close()
        self.renderer = MapRenderer(PMTiles(source))
      result = self._rasterize(origin, world_scale, aspect)
      return result if source.read_version() == source.version else None
    except (OSError, ValueError, RuntimeError, EOFError, OverflowError, IndexError, MemoryError, struct.error, zlib.error):
      self.close()
      return None

  def _rasterize(self, origin, world_scale, aspect):
    visible_width = round(RASTER_HEIGHT * aspect)
    if not 1 <= visible_width <= 1280:
      return None
    width, height = visible_width + 2 * PADDING, RASTER_HEIGHT + 2 * PADDING
    anchor = np.array([PADDING + visible_width * .5, PADDING + RASTER_HEIGHT * .64])
    scale = world_scale * RASTER_HEIGHT
    count = 1 << self.renderer.zoom
    low = np.floor((origin - (anchor + 8) / scale) * count).astype(int)
    high = np.floor((origin + ([width + 8, height + 8] - anchor) / scale) * count).astype(int)
    if not (0 <= low[1] <= high[1] < count) or math.prod(high - low + 1) > MAX_VISIBLE_TILES:
      return None
    wanted = ((x % count, y) for y in range(low[1], high[1] + 1) for x in range(low[0], high[0] + 1))
    tiles = [self.renderer.roads(x, y) for x, y in wanted]
    if self.renderer.roads.cache_info().currsize > 16:
      self.renderer.roads.cache_clear()
    if any(tile is None for tile in tiles):
      return None
    starts, ends, styles, levels, caps = self.renderer._merge_roads(tiles)
    if not len(starts):
      return None

    def project(points):
      delta = points - origin
      delta[:, 0] = (delta[:, 0] + .5) % 1. - .5
      return delta * scale + anchor

    starts, ends = project(starts), project(ends)
    visible = ((np.maximum(starts, ends) >= -8) & (np.minimum(starts, ends) <= [width + 8, height + 8])).all(axis=1)
    if not 0 < np.count_nonzero(visible) <= 8000:
      return None
    starts, ends, styles, levels, caps = starts[visible], ends[visible], styles[visible], levels[visible], caps[visible]
    radii = np.array([3.0, 2.3, 1.7, 1.25, 0.8])[styles]
    mask = np.zeros((height, width), np.uint8)
    layer_order = np.unique(levels)
    for level in layer_order:
      lane = levels == level
      if level > layer_order[0]:
        self.rasterize(mask, starts[lane], ends[lane], radii[lane] + 1, 0, overlay=True, caps=~caps[lane])
      self.rasterize(mask, starts[lane], ends[lane], radii[lane], 125 if level < 0 else 205)
    rgba = np.empty((height, width, 4), dtype=np.uint8)
    rgba[:, :, :3] = ROAD_COLOR
    rgba[:, :, 3] = mask
    return RoadLayer(rgba, origin, scale, tuple(anchor))
