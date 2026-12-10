"""Quick settings for the PV5 comma 3/3X."""

import pyray as rl

from openpilot.selfdrive.ui.carrot_param_cache import TimedSnapshotCache
from openpilot.selfdrive.ui.onroad.pv5_driving_view import (
  ACCENT, CARD_BG, CONTROL_ACTIVE_BG, DIVIDER, DISPLAY_LABELS, DISPLAY_VIEWS, INK, MUTED, SUMMARY_BG,
  layout_label,
)


NOO_KEY = 'Pv5N16Noo'
CAMERA_KEY = 'ShowCameraWithCluster'
PREVIEW_KEY = 'Pv5ModelNavMapPreview'
ATC_KEY = 'AutoTurnControl'
ATC_LAST_MODE_KEY = 'Pv5AtcLastMode'
_DEFAULT_ATC_MODE = 1
_LEGACY_ATC_MODE = 4
_ATC_MODE_LABELS = {1: '차선변경·턴', 2: '차선변경·턴+속도', 3: '속도'}
SWITCH_LABELS = {
  NOO_KEY: 'N16 NOO',
  ATC_KEY: 'ATC',
  PREVIEW_KEY: 'N16 지도 미리보기',
  CAMERA_KEY: 'HUD 연결 중 콤마 카메라 표시',
}
_SWITCH_DETAILS = {NOO_KEY: '경로 사용', PREVIEW_KEY: '정보 바만 화면에 표시'}
_CLOSE = 'close'
_OUTSIDE = object()
_PRESSED_BG = rl.Color(42, 59, 67, 255)


def _panel_scale(rect):
  # Preserve touch heights with the sidebar open and fit unusually narrow viewports.
  return min(rect.height / 1020, rect.width / 1620)


def panel_rect(rect):
  scale = _panel_scale(rect)
  return rl.Rectangle(rect.x + 24 * scale, rect.y + 25 * scale, .70 * rect.width, 970 * scale)


def _controls(rect):
  panel = panel_rect(rect)
  scale = _panel_scale(rect)
  inset = 30 * scale
  gap = 16 * scale
  inner_width = panel.width - 2 * inset
  tile_width = (inner_width - 2 * gap) / 3

  def box(x, y, width, height):
    return rl.Rectangle(panel.x + x, panel.y + y * scale, width, height * scale)

  close_width = 116 * scale
  controls = {_CLOSE: box(panel.width - inset - close_width, 16, close_width, 108)}
  switch_width = (inner_width - gap) / 2
  controls[NOO_KEY] = box(inset, 140, switch_width, 144)
  controls[ATC_KEY] = box(inset + switch_width + gap, 140, switch_width, 144)
  controls[PREVIEW_KEY] = box(inset, 300, inner_width, 144)
  controls[CAMERA_KEY] = box(inset, 460, inner_width, 144)
  for i, view in enumerate(DISPLAY_VIEWS):
    row, col = divmod(i, 3)
    controls[view] = box(inset + col * (tile_width + gap), 688 + 140 * row, tile_width, 124)
  return controls


def _hit(rect, point):
  for target, box in _controls(rect).items():
    if rl.check_collision_point_rec(point, box):
      return target
  return None if rl.check_collision_point_rec(point, panel_rect(rect)) else _OUTSIDE


def _rounded(box, color):
  rl.draw_rectangle_rounded(box, .36, 8, color)


class Pv5QuickSettings:
  def __init__(self, params, layout):
    self._params = params
    self._layout = layout
    self._switches = {
      key: TimedSnapshotCache(False, lambda key=key: self._read_switch(key))
      for key in SWITCH_LABELS if key != ATC_KEY
    }
    self._atc = TimedSnapshotCache((0, _DEFAULT_ATC_MODE), self._read_atc)
    self._pressed = None
    self._pressed_atc_enable = False
    self.visible = False

  def _read_switch(self, key):
    if key == CAMERA_KEY:
      # The generic getter decodes the registered INT and handles malformed values.
      return self._params.get(key, return_default=True) == 1
    if key == NOO_KEY:
      return self._params.get(key, return_default=True) is True
    return self._params.get_bool(key)

  def _read_atc(self):
    mode = self._params.get(ATC_KEY, return_default=True)
    last_mode = self._params.get(ATC_LAST_MODE_KEY, return_default=True)
    if type(mode) is not int or not 0 <= mode <= _LEGACY_ATC_MODE:
      mode = 0
    if type(last_mode) is not int or last_mode not in _ATC_MODE_LABELS:
      last_mode = _DEFAULT_ATC_MODE
    return mode, last_mode

  def open(self, now):
    self.cancel_press()
    self.visible = True
    self._refresh(now, force=True)

  def close(self):
    self.visible = False
    self.cancel_press()

  def cancel_press(self):
    self._pressed = None
    self._pressed_atc_enable = False

  def _refresh(self, now, *, force=False):
    for cache in self._switches.values():
      cache.refresh(now, force=force)
    self._atc.refresh(now, force=force)

  def press(self, rect, point):
    if self.visible:
      self._pressed = _hit(rect, point)
      if self._pressed == ATC_KEY:
        self._pressed_atc_enable = self._atc.value[0] == 0

  def release(self, rect, point, now):
    pressed = self._pressed
    atc_enable = self._pressed_atc_enable
    self.cancel_press()
    if not self.visible or pressed is None or pressed != _hit(rect, point):
      return
    if pressed is _OUTSIDE or pressed == _CLOSE:
      self.close()
    elif pressed == ATC_KEY:
      self._set_atc_enabled(atc_enable, now)
    elif pressed in self._switches:
      self._toggle(pressed, now)
    else:
      self._layout.select(pressed, now)

  def _toggle(self, key, now):
    cache = self._switches[key]
    enabled = not cache.value
    try:
      if key == CAMERA_KEY:
        self._params.put_int_nonblocking(key, int(enabled))
      else:
        self._params.put_bool_nonblocking(key, enabled)
    except Exception:
      return
    cache.store_pending(enabled, now)

  def _set_atc_enabled(self, enabled, now):
    try:
      if self._atc.has_pending_write:
        self._atc.refresh(now)
      if self._atc.has_pending_write:
        mode, last_mode = self._atc.value
      else:
        # Use the latest saved mode without changing the intent captured at press.
        mode, last_mode = self._read_atc()
        self._atc.store_observed((mode, last_mode), now)
      if mode == _LEGACY_ATC_MODE:
        # Leave the existing manager migration to preserve its right-lane add-on.
        return
      if bool(mode) == enabled:
        return
      if not enabled and mode != last_mode:
        self._params.put_int_nonblocking(ATC_LAST_MODE_KEY, mode)
        last_mode = mode
      mode = last_mode if enabled else 0
      self._params.put_int_nonblocking(ATC_KEY, mode)
    except Exception:
      return
    self._atc.store_pending((mode, last_mode), now)

  def render(self, rect, font, now):
    if not self.visible:
      return
    self._refresh(now)
    panel = panel_rect(rect)
    controls = _controls(rect)
    scale = _panel_scale(rect)
    rl.draw_rectangle_rounded(panel, .11, 10, SUMMARY_BG)
    rl.draw_rectangle_rounded_lines_ex(panel, .11, 10, 2 * scale, DIVIDER)

    layout_label('빠른 설정', panel.x + 36 * scale, panel.y + 70 * scale, 62 * scale, font, align='left_center')
    close = controls[_CLOSE]
    _rounded(close, _PRESSED_BG if self._pressed == _CLOSE else CARD_BG)
    x, y = close.x + close.width / 2, close.y + close.height / 2
    span = 17 * scale
    rl.draw_line_ex(rl.Vector2(x - span, y - span), rl.Vector2(x + span, y + span), 6 * scale, INK)
    rl.draw_line_ex(rl.Vector2(x - span, y + span), rl.Vector2(x + span, y - span), 6 * scale, INK)

    atc_mode, _ = self._atc.value
    for key, label in SWITCH_LABELS.items():
      if key == ATC_KEY:
        enabled, detail = atc_mode != 0, _ATC_MODE_LABELS.get(atc_mode, '')
      else:
        enabled, detail = self._switches[key].value, _SWITCH_DETAILS.get(key, '')
      self._draw_switch(controls[key], label, detail, enabled, self._pressed == key, scale, font)

    layout_label('콤마 화면 레이아웃', panel.x + 36 * scale, panel.y + 646 * scale, 43 * scale, font, MUTED, 'left_center')
    for view, label in zip(DISPLAY_VIEWS, DISPLAY_LABELS, strict=True):
      box = controls[view]
      selected = view == self._layout.selected
      background = CONTROL_ACTIVE_BG if selected else CARD_BG
      _rounded(box, _PRESSED_BG if self._pressed == view else background)
      if selected:
        rl.draw_rectangle_rounded_lines_ex(box, .36, 8, 3 * scale, ACCENT)
        rl.draw_circle_v(rl.Vector2(box.x + 23 * scale, box.y + box.height / 2), 7 * scale, ACCENT)
      layout_label(label, box.x + box.width / 2, box.y + box.height / 2,
                   46 * scale, font, ACCENT if selected else INK)

  @staticmethod
  def _draw_switch(box, label, detail, enabled, pressed, scale, font):
    _rounded(box, _PRESSED_BG if pressed else CARD_BG)
    y = box.y + box.height / 2
    x = box.x + 31 * scale
    layout_label(label, x, y - 21 * scale if detail else y, 54 * scale, font, align='left_center')
    if detail:
      layout_label(detail, x, y + 28 * scale, 33 * scale, font, MUTED, 'left_center')
    track = rl.Rectangle(box.x + box.width - 157 * scale, y - 33 * scale, 126 * scale, 66 * scale)
    rl.draw_rectangle_rounded(track, 1., 8, ACCENT if enabled else DIVIDER)
    knob_x = track.x + (93 if enabled else 33) * scale
    rl.draw_circle_v(rl.Vector2(knob_x, y), 25 * scale, SUMMARY_BG if enabled else MUTED)
