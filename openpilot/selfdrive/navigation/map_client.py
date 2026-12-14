"""Nonblocking model map input. Unsupported driving models do no map work."""
import logging
import re
import time

import numpy as np

from openpilot.common.big_model_catalog import model_spec
from openpilot.selfdrive.navigation.helpers import navigation_input
from openpilot.selfdrive.navigation.source import vehicle_instruction_deadline, vehicle_route_status


N16_NOO_PARAM = 'Pv5N16Noo'
N16_NOO_POLL_INTERVAL = .25
KR_V8_ID = 'n16-kr-v8'


class MapInput:
  def __init__(self, *, pv5: bool = False, params=None):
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
      try:
        sha = model_spec(KR_V8_ID)['sha256']
        if not isinstance(sha, str) or re.fullmatch('[0-9a-f]{64}', sha) is None:
          raise ValueError('invalid KR v8 model identity')
        self.kr_v8_sha256 = sha
      except (OSError, ValueError, KeyError, TypeError) as exc:
        logging.getLogger(__name__).error('KR v8 catalog identity unavailable (%s)', type(exc).__name__)

  def update(self, model, sm, speed):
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
    if self.kr_v8_selected and (not kr_v8_model or not self.pv5):
      if not self.kr_v8_invalid_logged:
        logging.getLogger(__name__).error('KR v8 navigation input identity mismatch; refusing navigation inputs')
        self.kr_v8_invalid_logged = True
      self.image = None
      return {}
    kr_v8 = self.pv5 and self.kr_v8_selected and kr_v8_model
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
        if (buf.width, buf.height) == (256, 256) and len(buf.data) >= 65536:
          self.image = np.frombuffer(buf.data, np.uint8, count=65536).reshape(256, 256).copy()
          self.image_time_ns = int(self.client.timestamp_eof)
          self.image_time = self.image_time_ns * 1e-9
          self.route_time = self.client.timestamp_sof
    result = {}
    if sm.valid['navInstructionCarrot'] and 0 <= now - sm.recv_time['navInstructionCarrot'] < 2:
      instruction = sm['navInstructionCarrot']
      try:
        route = sm['navRoute']
      except KeyError:
        route = None
      vehicle_claimed, vehicle_paired = vehicle_route_status(route, instruction)
      fresh_image = (self.image is not None and 0 <= now - self.image_time < .5
                     and route is not None and self.route_time != 0 and self.route_time == route.carrotRouteId and sm.valid['navRoute'])
      instruction_deadline = int((sm.recv_time['navInstructionCarrot'] + 2.) * 1e9)
      if vehicle_claimed:
        if not ((pv5_n16 or kr_v8) and vehicle_paired and sm.valid['navRoute']):
          return result
        instruction_deadline = min(instruction_deadline, vehicle_instruction_deadline(instruction, now))
        if not instruction_deadline:
          return result
      result['navigation'] = (np.zeros(47, dtype=np.float32) if kr_v8 else
                              navigation_input(instruction.allManeuvers,
                                               max(0., speed) * (now - sm.recv_time['navInstructionCarrot']),
                                               filter_n16_maneuvers=(pv5_n16 or kr_v8)))
      if fresh_image:
        result['nav_map'] = self.image
        if note_map is not None:
          note_map((int(self.route_time), self.image_time_ns,
                    min(self.image_time_ns + 500_000_000, instruction_deadline)))
    return result
