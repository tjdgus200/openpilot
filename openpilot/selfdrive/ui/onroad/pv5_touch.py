"""Classify the primary touch before native onroad controls consume it."""

from enum import Enum, auto


class TouchTarget(Enum):
  CANVAS = auto()
  LAYOUT = auto()
  WHEEL = auto()
  PANEL = auto()
  NAV_BADGE = auto()
  NAV_MAP = auto()


class Pv5Touch:
  def __init__(self):
    self.reset()

  def reset(self):
    self.target = None
    self.moved = False

  def press(self, target, point, scale, now):
    self.target = target
    self.moved = False
    self._start = point
    self._scale = max(.65, scale)
    self._started = now

  def move(self, point):
    dx, dy = point.x - self._start.x, point.y - self._start.y
    self.moved |= dx * dx + dy * dy > (24 * self._scale) ** 2
    return dx, dy

  def release(self, point, now):
    dx, dy = self.move(point)
    tap = not self.moved
    swipe = 0
    if 0 <= now - self._started <= 1.25 and abs(dx) >= 96 * self._scale and abs(dx) >= 1.45 * abs(dy):
      swipe = 1 if dx > 0 else -1
    target = self.target
    self.reset()
    return target, tap, swipe
