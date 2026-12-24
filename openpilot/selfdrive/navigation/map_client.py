"""Nonblocking model map input. Unsupported driving models do no map work."""
import logging
import math
import re
import time
from typing import NamedTuple

import numpy as np

from openpilot.common.big_model_catalog import model_spec
from openpilot.selfdrive.navigation.helpers import NavigationInputTracker, VALHALLA_COMMAND_COUNT
from openpilot.selfdrive.navigation.odin import encode_nav_instruction
from openpilot.selfdrive.navigation.pv5_commands import navigation_input
from openpilot.selfdrive.navigation.source import (VEHICLE_INSTRUCTION_TTL_NS, fresh_navigation_stamp,
                                                    vehicle_instruction_deadline, vehicle_route_status)


N16_NOO_PARAM = 'Pv5N16Noo'
N16_NOO_POLL_INTERVAL = .25
KR_V8_ID = 'n16-kr-v8'
N16_MAP_FRAMES = 4  # 20 Hz camera, 5 Hz map selection
N16_MAP_PERIOD_NS = 200_000_000
# Only the PV5 live renderer uses the two high bits in the map stream's frame
# sequence. Route and render timestamp keep their existing VisionIPC fields.
LIVE_MAP_TAG = 1 << 31
KR_MAP_HEADING = 1 << 30
MAP_MODE_MASK = LIVE_MAP_TAG | KR_MAP_HEADING


def live_map_frame_id(frame, kr_v8):
  return frame & ~MAP_MODE_MASK | LIVE_MAP_TAG | (KR_MAP_HEADING if kr_v8 else 0)


def map_heading_matches(frame, kr_v8, require_live):
  if frame is None or not frame & LIVE_MAP_TAG:
    return not require_live
  return bool(frame & KR_MAP_HEADING) == kr_v8


class _MapSlot(NamedTuple):
  pixels: np.ndarray
  route: int
  source_ns: int
  selected_ns: int
  frame: int
  link: object


class _StockMapInput:
  def __init__(self, *, nav_command_enabled: bool | None = None):
    self.client = None
    self.retry_at = 0.
    self.image = None
    self.image_time = 0.
    self.image_time_ns = 0
    self.route_time = 0
    self.instruction_route = None
    self.nav_tracker = NavigationInputTracker()
    # Preserve carrot-wip's existing command input. NavModelCommand belongs
    # to another branch and is not a registered parameter here.
    self._commands_enabled = True if nav_command_enabled is None else nav_command_enabled

  def _poll_commands_enabled(self, now: float) -> bool:
    return self._commands_enabled

  def update(self, model, sm, speed):
    # Jetlink can join or fall back inside run(), after this frame's inputs
    # are collected. Keep the external linear and internal log vectors separate.
    internal = getattr(model, 'small', model)
    k_nav = getattr(internal, 'k_navigation', False)
    if not k_nav and 'nav_map' not in getattr(model, 'views', {}):
      self.image = None
      self.nav_tracker.reset()
      return {}
    note_map = getattr(model, "set_nav_metadata", None)
    if note_map is not None:
      note_map(None)
    now = time.monotonic()
    if self.client is None:
      from msgq.visionipc import VisionIpcClient, VisionStreamType
      self.client = VisionIpcClient('mapsd', VisionStreamType.VISION_STREAM_MAP, True)
    if not self.client.is_connected() and now >= self.retry_at:
      self.client.connect(False)
      self.retry_at = now + 1.
    if self.client.is_connected():
      buf = self.client.recv(0)
      if buf is not None:
        self.image = None
        if (buf.width, buf.height) == (256, 256) and len(buf.data) >= 65536:
          self.image = np.frombuffer(buf.data, np.uint8, count=65536).reshape(256, 256).copy()
          self.image_time_ns = int(self.client.timestamp_eof)
          self.image_time = self.image_time_ns * 1e-9
          self.route_time = self.client.timestamp_sof
    result = {}
    if sm.valid['navInstructionCarrot'] and 0 <= now - sm.recv_time['navInstructionCarrot'] < 2:
      route = sm['navRoute'].carrotRouteId if sm.valid['navRoute'] else None
      if route != self.instruction_route:
        self.nav_tracker.reset()
        self.instruction_route = route
      nav_map_valid = (
        self.image is not None and 0 <= now - self.image_time < .5
        and self.route_time != 0 and self.route_time == sm['navRoute'].carrotRouteId and sm.valid['navRoute']
      )
      if self._poll_commands_enabled(now):
        if k_nav:
          ni = sm['navInstructionCarrot']
          result['k_navigation'] = encode_nav_instruction(
            ni.maneuverType, ni.maneuverModifier, float(ni.maneuverDistance),
            distance_mode='log1p', include_destination=True,
          )
        result['navigation'] = self.nav_tracker.update(
          sm['navInstructionCarrot'].allManeuvers,
          max(0., speed) * (now - sm.recv_time['navInstructionCarrot']),
          now,
          speed,
          nav_map_valid=nav_map_valid,
        )
      else:
        self.nav_tracker.reset()
        result['navigation'] = np.zeros(VALHALLA_COMMAND_COUNT + 1, dtype=np.float32)
      if nav_map_valid:
        result['nav_map'] = self.image
        if note_map is not None:
          note_map((int(self.route_time), self.image_time_ns,
                    min(self.image_time_ns + 500_000_000, int((sm.recv_time['navInstructionCarrot'] + 2.) * 1e9))))
    else:
      self.nav_tracker.reset()
    return result


class MapInput(_StockMapInput):
  def __init__(self, *, pv5: bool = False, params=None, nav_command_enabled: bool | None = None):
    if not pv5:
      self.pv5 = False
      super().__init__(nav_command_enabled=nav_command_enabled)
      return
    self.n16_onnx_sha = self.n16_egpu_checkpoint = None
    self.params = params
    self.pv5 = bool(pv5)
    self.n16_noo_enabled = True
    self.next_noo_poll = 0.
    if pv5:
      try:
        n16 = model_spec('n16')
        sha256, checkpoint = n16['sha256'], n16['checkpoint']
        if re.fullmatch('[0-9a-f]{64}', sha256) is None or not isinstance(checkpoint, str) or not checkpoint.strip():
          raise ValueError('invalid N16 model identity')
      except (OSError, ValueError, KeyError, TypeError) as exc:
        logging.getLogger(__name__).warning('Using legacy navigation inputs: N16 catalog unavailable (%s)', type(exc).__name__)
      else:
        self.n16_onnx_sha = sha256
        self.n16_egpu_checkpoint = checkpoint + '/12800'
    self.client = None
    self.retry_at = 0.
    self.image = None
    self.image_time = 0.
    self.image_time_ns = 0
    self.route_time = 0
    self._n16_slot = None
    self.live_model_id = None
    self.kr_v8_sha256 = None
    self.kr_v8_selected = False
    self.kr_v8_invalid_logged = False
    if pv5:
      try:
        from openpilot.common.big_model_catalog import effective_id
        self.kr_v8_selected = effective_id() == KR_V8_ID
      except (OSError, ValueError, KeyError, TypeError) as exc:
        logging.getLogger(__name__).error('Unable to resolve boot model identity (%s)', type(exc).__name__)
    if self.kr_v8_selected:
      self._load_kr_v8_identity()

  def _load_kr_v8_identity(self):
    try:
      sha = model_spec(KR_V8_ID)['sha256']
      if not isinstance(sha, str) or re.fullmatch('[0-9a-f]{64}', sha) is None:
        raise ValueError('invalid KR v8 model identity')
      self.kr_v8_sha256 = sha
    except (OSError, ValueError, KeyError, TypeError) as exc:
      logging.getLogger(__name__).error('KR v8 catalog identity unavailable (%s)', type(exc).__name__)

  def _select_n16_map(self, previous, link, frame, now_ns):
    # The latest received image stays in self.image. Only the selected map
    # enters the model. Never move its render timestamp forward on reuse.
    if previous is not None and previous.link is link and previous.route == self.route_time:
      elapsed = now_ns - previous.selected_ns
      frames = (frame - previous.frame) & 0xffffffff
      if (0 <= now_ns - previous.source_ns < 500_000_000 and 0 <= elapsed and
          (previous.pixels is self.image or
           (previous.source_ns < self.image_time_ns and frames < N16_MAP_FRAMES and elapsed < N16_MAP_PERIOD_NS))):
        # If no new image was ready at the boundary, take the next arrival
        # immediately instead of starting another four-frame wait.
        return previous
    return _MapSlot(self.image, self.route_time, self.image_time_ns, now_ns, frame, link)

  def update(self, model, sm, speed, *, camera_frame=None, live_model_id=None):
    if not self.pv5:
      return super().update(model, sm, speed)
    previous, self._n16_slot = self._n16_slot, None
    live_selected = live_model_id is not None
    if live_model_id != self.live_model_id:
      self.live_model_id = live_model_id
      previous, self.image = None, None
      if live_model_id == KR_V8_ID and self.kr_v8_sha256 is None:
        self._load_kr_v8_identity()
    if 'nav_map' not in getattr(model, 'views', {}):
      self.image = None
      return {}
    note_map = getattr(model, "set_nav_metadata", None)
    if note_map is not None:
      note_map(None)
    now = time.monotonic()
    # Jetlink negotiates an ONNX hash. The eGPU artifact identifies its checkpoint and step.
    pv5_n16 = self.n16_onnx_sha is not None and (
      getattr(getattr(model, 'spec', None), 'sha256', None) == self.n16_onnx_sha
      or getattr(model, 'checkpoint', None) == self.n16_egpu_checkpoint)
    kr_v8_model = bool(self.kr_v8_sha256) and getattr(getattr(model, 'spec', None), 'sha256', None) == self.kr_v8_sha256
    kr_v8_selected = live_model_id == KR_V8_ID if live_selected else self.kr_v8_selected
    if kr_v8_selected and not kr_v8_model:
      if not self.kr_v8_invalid_logged:
        logging.getLogger(__name__).error('KR v8 navigation input identity mismatch; refusing navigation inputs')
        self.kr_v8_invalid_logged = True
      self.image = None
      return {}
    kr_v8 = kr_v8_selected and kr_v8_model
    link = getattr(model, 'client', None)
    # Only the pinned JetLink N16 supports exact in-band seeds. An eGPU
    # checkpoint match or legacy one-frame staging must not enable pacing.
    n16_exact = (self.pv5 and self.n16_onnx_sha is not None and getattr(link, 'n16_exact_map', False)
                 and getattr(getattr(model, 'spec', None), 'sha256', None) == self.n16_onnx_sha)
    cadence = (kr_v8 or n16_exact) and camera_frame is not None and getattr(link, 'deferred_nav', False)
    if kr_v8:
      self.kr_v8_invalid_logged = False
    if pv5_n16 or kr_v8:
      if self.params is not None and now >= self.next_noo_poll:
        self.next_noo_poll = now + N16_NOO_POLL_INTERVAL
        try:
          self.n16_noo_enabled = self.params.get(N16_NOO_PARAM, return_default=True) is not False
        except Exception:
          # Older native Params registries keep the startup default. A failed
          # poll leaves the last known setting in effect.
          pass
      if not self.n16_noo_enabled:
        # Both runners zero missing inputs. Clearing the source cache and the
        # metadata also prevents reusing a deferred Jetson map while disabled.
        self.image = None
        return {}
    if self.client is None:
      from msgq.visionipc import VisionIpcClient, VisionStreamType
      self.client = VisionIpcClient('mapsd', VisionStreamType.VISION_STREAM_MAP, True)
    if not self.client.is_connected() and now >= self.retry_at:
      self.client.connect(False)
      self.retry_at = now + 1.
    if self.client.is_connected():
      buf = self.client.recv(0)
      if buf is not None:
        self.image = None
        valid_heading = map_heading_matches(getattr(self.client, 'frame_id', None), kr_v8, live_selected)
        if valid_heading and (buf.width, buf.height) == (256, 256) and len(buf.data) >= 65536:
          self.image = np.frombuffer(buf.data, np.uint8, count=65536).reshape(256, 256).copy()
          self.image_time_ns = int(self.client.timestamp_eof)
          self.image_time = self.image_time_ns * 1e-9
          self.route_time = self.client.timestamp_sof
          if cadence and not self.image.any():  # mapsd also signals unavailable tiles with a blank image
            self.image = None
    elif cadence:
      self.image = None
    # The map producer can publish during recv. Check both the map and its
    # instruction against a clock sampled after that receive.
    post_receive_clock = not cadence and not kr_v8
    result = {}
    instruction_deadline = None
    if sm.valid['navInstructionCarrot']:
      received = sm.recv_time['navInstructionCarrot']
      if post_receive_clock:
        now = time.monotonic()
        now_ns = round(now * 1e9)
        received_ns = received * 1e9
        if math.isfinite(received_ns):
          received_ns = round(received_ns)
          if 0 <= now_ns - received_ns < 2_000_000_000:
            instruction_deadline = received_ns + 2_000_000_000
      elif 0 <= now - received < 2.:
        instruction_deadline = int((received + 2.) * 1e9)
    if instruction_deadline is not None:
      instruction = sm['navInstructionCarrot']
      try:
        route = sm['navRoute']
      except KeyError:
        route = None
      vehicle_claimed, vehicle_paired = vehicle_route_status(route, instruction)
      # Compare like clocks after recv. Two floating-point conversions of
      # the same timestamp can otherwise make a new image appear future-dated.
      stamp = self.image_time_ns
      if cadence:
        now_ns = time.monotonic_ns()
        in_time = 0 <= now_ns - stamp < 500_000_000
      elif kr_v8:
        in_time = 0 <= now - self.image_time < .5
      else:
        # Older caches may only have a seconds timestamp.
        if not stamp and math.isfinite(self.image_time * 1e9):
          stamp = round(self.image_time * 1e9)
        in_time = fresh_navigation_stamp(stamp, now_ns, 500_000_000)
      fresh_image = (self.image is not None and in_time
                     and route is not None and self.route_time != 0 and self.route_time == route.carrotRouteId and sm.valid['navRoute'])
      if vehicle_claimed:
        paired = (pv5_n16 or kr_v8) and vehicle_paired and sm.valid['navRoute']
        if paired and post_receive_clock:
          vehicle_stamp = getattr(instruction, 'pv5VehicleMonoTime', 0)
          vehicle_deadline = (vehicle_stamp + VEHICLE_INSTRUCTION_TTL_NS
                              if fresh_navigation_stamp(vehicle_stamp, now_ns, VEHICLE_INSTRUCTION_TTL_NS) else 0)
        else:
          vehicle_deadline = vehicle_instruction_deadline(instruction, now) if paired else 0
        instruction_deadline = min(instruction_deadline, vehicle_deadline)
        if not instruction_deadline:
          if cadence:
            self.image = None
          return result
      result['navigation'] = (np.zeros(47, dtype=np.float32) if kr_v8 else
                              navigation_input(instruction.allManeuvers,
                                               max(0., speed) * (now - received),
                                               filter_n16_maneuvers=(pv5_n16 or kr_v8)))
      if fresh_image:
        pixels = self.image
        if cadence:
          self._n16_slot = self._select_n16_map(None if getattr(model, 'reset', False) else previous,
                                             link, int(camera_frame), now_ns)
          pixels, stamp = self._n16_slot.pixels, self._n16_slot.source_ns
        result['nav_map'] = pixels
        if note_map is not None:
          note_map((int(self.route_time), stamp, min(stamp + 500_000_000, instruction_deadline)))
    if cadence and self._n16_slot is None:
      self.image = None
    return result
