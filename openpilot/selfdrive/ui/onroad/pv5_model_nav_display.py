"""Display of the Jetson NOO input on the PV5 comma driving UI."""
import math

import pyray as rl

from openpilot.common.params import UnknownKeyName
from openpilot.selfdrive.navigation.model_input_preview import PREVIEW_PARAM, read_preview, read_status
from openpilot.selfdrive.ui.onroad.pv5_driving_view import CARD_BG, DIVIDER, MUTED, layout_label, layout_scale

MAP_SIZE = 256
POLL_SECONDS = .25
PREVIOUS_MAP_HOLD_NS = 500_000_000
MANEUVERS = {
  8: '직진', 9: '완만한 우회전', 10: '우회전', 11: '급우회전', 12: '유턴', 13: '유턴',
  14: '급좌회전', 15: '좌회전', 16: '완만한 좌회전',
  17: '진입로', 18: '우측 진입로', 19: '좌측 진입로', 20: '우측 출구', 21: '좌측 출구',
  22: '직진 분기', 23: '우측 분기', 24: '좌측 분기', 26: '회전교차로', 27: '회전로 출구',
}
MAP_LABELS = {'ready': '지도 입력 있음', 'blank': '지도 빈 입력', 'missing': '지도 입력 없음', 'unknown': '지도 확인 불가'}
MAP_PLACEHOLDERS = {'ready': '미리보기 대기', 'blank': '표시할 지도 없음', 'missing': '표시할 지도 없음',
                    'unknown': 'NOO 입력 확인 불가'}


def model_nav_labels(status, map_state: str) -> tuple[str, str]:
  if status is None:
    return '안내 확인 불가', MAP_LABELS[map_state]
  nav_state = status['navigation_state']
  if nav_state == 'command':
    maneuver = MANEUVERS.get(status['command'], '방향 안내')
    if status['distance_m'] is not None:
      maneuver = f"{maneuver} {status['distance_m']:.0f}m"
  else:
    maneuver = '안내 없음' if nav_state == 'zero' else '안내 입력 없음'
  return maneuver, MAP_LABELS[map_state]


class Pv5ModelNavDisplay:
  def __init__(self, params):
    self._params = params
    self._next_status = self._next_setting = self._next_image_retry = 0.
    self._session = None
    self._status = None
    self._status_deadline_ns = None
    self._enabled = False
    self._model_check = None
    self._model_active = False
    self._texture = None
    self._image_ns = None
    self._texture_hold_limit_ns = None
    self._gap_deadline_ns = None
    self._last_update_ns = None
    self._attempted_image_ns = None
    self.preview_visible = False
    self.map_state = 'unknown'
    self.expanded = False
    self.card = None

  def _release_texture(self):
    if self._texture is not None:
      rl.unload_texture(self._texture)
      self._texture = None
    self._image_ns = None
    self._texture_hold_limit_ns = None
    self._gap_deadline_ns = None

  def close(self):
    self._release_texture()
    self._attempted_image_ns = None
    self._next_status = self._next_setting = 0.
    self._session = self._status = None
    self._status_deadline_ns = None
    self._last_update_ns = None
    self._enabled = self.preview_visible = False
    self.map_state = 'unknown'
    self.expanded = False
    self.card = None

  def active_model(self, now, session):
    if (self._model_check is None or self._model_check[0] != session
        or not 0 <= now - self._model_check[1] < POLL_SECONDS):
      self._model_check = session, now
      try:
        self._model_active = self._params.get('UsbGpuNavModel') is True
      except (UnknownKeyName, OSError, ValueError):
        self._model_active = False
    return self._model_active

  def toggle_preview(self, now: float):
    enabled = not self.preview_visible
    try:
      self._params.put_bool_nonblocking(PREVIEW_PARAM, enabled)
    except (UnknownKeyName, OSError, ValueError, RuntimeError):
      return
    self._enabled = enabled
    self._next_setting = now + POLL_SECONDS
    self.expanded = False
    if not enabled:
      self.preview_visible = False
      self.card = None
      self._release_texture()
      self._attempted_image_ns = None

  def update(self, now: float, session: int, session_start: float, *, visible: bool,
             preview_allowed: bool) -> tuple[str, str] | None:
    if not visible or not (math.isfinite(now * 1e9) and math.isfinite(session_start * 1e9)
                           and 0 <= session_start <= now):
      self.close()
      return None
    if self._session != session:
      self.close()
      self._session = session
    now_ns = int(now * 1e9)
    if self._last_update_ns is not None and now_ns < self._last_update_ns:
      self.close()
      return None
    self._last_update_ns = now_ns
    deadline_reached = self._status_deadline_ns is not None and now_ns >= self._status_deadline_ns
    regular_poll = now >= self._next_status
    poll_status = regular_poll or deadline_reached
    if regular_poll:
      self._next_status = now + POLL_SECONDS
    if poll_status:
      self._status = read_status(now_ns=now_ns)
    status = self._status
    if status is not None and not int(session_start * 1e9) <= status['updated_ns'] <= now_ns < status['expires_ns']:
      status = None
    if poll_status:
      self._status_deadline_ns = None
      if status is not None:
        # Arm only a future deadline so an unchanged snapshot cannot retrigger the refresh.
        map_deadline = status['map_expires_ns']
        self._status_deadline_ns = map_deadline if now_ns < map_deadline else status['expires_ns']
    self.map_state = 'unknown' if status is None else (
      status['map_state'] if now_ns < status['map_expires_ns'] else 'missing')
    if preview_allowed and now >= self._next_setting:
      self._next_setting = now + POLL_SECONDS
      try:
        self._enabled = self._params.get(PREVIEW_PARAM) is True
      except (UnknownKeyName, OSError, ValueError):
        self._enabled = False
    self.card = None
    if not self._enabled:
      self.expanded = False
    self.preview_visible = preview_allowed and self._enabled
    if not self.preview_visible or status is None:
      self._release_texture()
      self._attempted_image_ns = None
    elif self.map_state in ('blank', 'missing'):
      self._attempted_image_ns = None
      if self._texture_hold_limit_ns is not None:
        if self._gap_deadline_ns is None:
          self._gap_deadline_ns = min(self._texture_hold_limit_ns, now_ns + PREVIOUS_MAP_HOLD_NS)
        if now_ns >= self._gap_deadline_ns:
          self._release_texture()
    elif not status['preview']:
      self._release_texture()
      self._attempted_image_ns = None
    else:
      image_ns = status['map_image_ns']
      if image_ns != self._image_ns and (image_ns != self._attempted_image_ns or now >= self._next_image_retry):
        self._attempted_image_ns = image_ns
        self._next_image_retry = now + POLL_SECONDS
        self._update_texture(status, now_ns)
      if self._texture is not None and self._image_ns == image_ns:
        self._gap_deadline_ns = None
        self._texture_hold_limit_ns = min(status['expires_ns'],
                                          status['map_expires_ns'] + PREVIOUS_MAP_HOLD_NS)
    return model_nav_labels(status, self.map_state)

  def _update_texture(self, status, now_ns: int):
    pixels = read_preview(status, now_ns=now_ns)
    if pixels is None or len(pixels) != MAP_SIZE * MAP_SIZE:
      self._release_texture()
      return
    buffer = rl.ffi.from_buffer(pixels)
    pointer = rl.ffi.cast('void *', buffer)
    if self._texture is None:
      image = rl.Image(pointer, MAP_SIZE, MAP_SIZE, 1, rl.PIXELFORMAT_UNCOMPRESSED_GRAYSCALE)
      texture = rl.load_texture_from_image(image)
      if texture.id == 0:
        return
      self._texture = texture
      rl.set_texture_filter(texture, rl.TEXTURE_FILTER_POINT)
    else:
      rl.update_texture(self._texture, pointer)
    self._image_ns = status['map_image_ns']

  def render(self, rect, footer: float, font):
    if not self.preview_visible:
      return
    scale = layout_scale(rect)
    inset = 16 * scale
    title_height = 50 * scale
    available = rect.height - footer - 186 * scale
    limit = available - title_height - 2 * inset
    width = rect.width / 2 if self.expanded else min(448 * scale, rect.width * .32) + 2 * inset
    size = min(width - 2 * inset, limit)
    if size <= 0:
      return
    height = size + 2 * inset + title_height
    if not self.expanded:
      width = size + 2 * inset
    x = rect.x + rect.width * (1. if self.expanded else .95) - width
    y = rect.y + 132 * scale + (available - height) / 2
    card = rl.Rectangle(x, y, width, height)
    self.card = card
    tile = rl.Rectangle(x + (width - size) / 2, y + title_height, size, size)
    rl.draw_rectangle_rounded(card, .08, 8, CARD_BG)
    rl.draw_rectangle_rounded_lines_ex(card, .08, 8, 2 * scale, DIVIDER)
    previous_map = self.map_state in ('blank', 'missing') and self._gap_deadline_ns is not None
    title = '직전 모델 지도' if previous_map else '모델 지도 입력'
    layout_label(title, x + width / 2, y + title_height / 2, 31 * scale, font)
    rl.draw_rectangle_rec(tile, rl.BLACK)
    current_map = self.map_state == 'ready' and self._image_ns == self._status['map_image_ns']
    if self._texture is not None and (previous_map or current_map):
      rl.draw_texture_pro(self._texture, rl.Rectangle(0, 0, MAP_SIZE, MAP_SIZE), tile, rl.Vector2(0, 0), 0., rl.WHITE)
    else:
      layout_label(MAP_PLACEHOLDERS[self.map_state], x + width / 2, tile.y + size / 2, 27 * scale, font, MUTED)
