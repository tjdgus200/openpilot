"""Selected-mode consumption of the existing Naver map media stream."""
from dataclasses import dataclass
from io import BytesIO
import threading
import time

import pyray as rl

from openpilot.selfdrive.carrot.cluster.cluster_h264_decoder import (
  HardwareH264DecoderError, create_tici_h264_decoder,
)

MAX_PAYLOAD = 1024 * 1024
MAX_PIXELS = 1280 * 720
MAX_FRAME_AGE = 3.0  # existing Carrot map stream stall timeout
MIN_IMAGE_INTERVAL = .12

# Same external-texture sampling as the cluster's Naver image renderer.
EXTERNAL_VERTEX = """
#version 300 es
precision mediump float;
in vec3 vertexPosition;
in vec2 vertexTexCoord;
uniform mat4 mvp;
out vec2 fragTexCoord;
void main() {
  fragTexCoord = vertexTexCoord;
  gl_Position = mvp * vec4(vertexPosition, 1.0);
}
"""
EXTERNAL_FRAGMENT = """
#version 300 es
#extension GL_OES_EGL_image_external_essl3 : enable
precision mediump float;
in vec2 fragTexCoord;
uniform samplerExternalOES mapTexture;
out vec4 fragColor;
void main() {
  fragColor = texture(mapTexture, fragTexCoord);
}
"""


@dataclass(frozen=True)
class PhoneMapFrame:
  sequence: int
  received: float
  width: int
  height: int
  rgba: bytes | None = None
  hardware: object | None = None


class PhoneMapIngress:
  """Decode only the existing map_main stream outside the UI rendering thread."""
  _gate = threading.Lock()

  def __init__(self, session, decoder_factory=create_tici_h264_decoder):
    self.session = session
    self.frame = None
    self.decoder_factory = decoder_factory
    self.decoder = None
    self.hardware_failed = False
    self.config = b""
    self.codec_size = None
    self.sequence = -1
    self.last_packet = 0.
    self.waiting_for_keyframe = True
    self.stop = threading.Event()
    self.thread = None

  def start(self, params):
    from uuid import uuid4

    self.thread = threading.Thread(target=self._run, args=(params, uuid4().hex), daemon=True, name="nav_phone")
    self.thread.start()

  def close(self):
    self.stop.set()

  def _run(self, params, token):
    from openpilot.cereal import messaging

    while not self.stop.is_set():
      if self._gate.acquire(timeout=.1):
        break
    else:
      return
    try:
      socket = messaging.sub_sock("carrotNaviMedia", timeout=100)
      params.put_nonblocking("CarrotNaviWebBootstrapRequest", token)
      while not self.stop.is_set():
        event = messaging.recv_one(socket)
        now = time.monotonic()
        if event is not None and event.valid and not self.stop.is_set():
          self.consume(event.carrotNaviMedia, now)
        if self.frame is not None and now - self.frame.received >= MAX_FRAME_AGE:
          self.frame = None
          self._close_decoder()
          self.waiting_for_keyframe = True
    except (OSError, RuntimeError, ValueError, MemoryError):
      return
    finally:
      self.frame = None
      try:
        self._close_decoder()
      finally:
        self._gate.release()

  def _close_decoder(self):
    if self.decoder is not None:
      self.decoder.close()
      self.decoder = None

  def consume(self, media, now):
    if (media.schemaVersion != 1 or media.sessionId != self.session or media.name != "map_main"
        or media.kind not in ("render", "web_render")):
      return
    received = media.receivedMonoTimeNanos / 1e9
    fresh = received > 0 and 0 <= now - received < MAX_FRAME_AGE
    if not media.present or media.messageType == 4:
      if not fresh or received < self.last_packet:
        return
      self.frame = None
      self._close_decoder()
      self.waiting_for_keyframe = True
      self.config = b""
      self.sequence, self.last_packet = -1, received
      return
    size = media.width, media.height
    if not all(0 < dimension <= 1280 for dimension in size) or size[0] * size[1] > MAX_PIXELS:
      return
    payload = media.payload
    if not 0 < len(payload) <= MAX_PAYLOAD:
      return
    is_h264 = media.messageType in (2, 3)
    if is_h264 and (media.formatOrReason != 3 or not payload.startswith((b"\x00\x00\x01", b"\x00\x00\x00\x01"))):
      return
    if media.messageType == 2:
      restarted = media.kind == "render" and fresh and received > self.last_packet and media.sequence <= self.sequence
      if len(payload) <= 64 * 1024 and (not self.config or restarted or received >= self.last_packet):
        if restarted or (payload, size) != (self.config, self.codec_size):
          self.frame = None
          self._close_decoder()
          self.config, self.codec_size = payload, size
          self.waiting_for_keyframe = True
        if restarted:
          self.sequence = media.sequence
          self.hardware_failed = False
        self.last_packet = max(received, self.last_packet)
      return
    if not fresh or received < self.last_packet:
      return
    if media.sequence <= self.sequence:
      # A JPEG-only worker can restart without a codec-config announcement.
      if media.messageType != 1 or now - self.last_packet < MAX_FRAME_AGE:
        return
      self.sequence = -1
    if media.messageType == 1:
      if self.frame is None or received - self.frame.received >= MIN_IMAGE_INTERVAL:
        self._decode_image(payload, media.sequence, received, size, media.formatOrReason)
    elif media.messageType == 3:
      self._decode_h264(media, payload, received, size)

  def _decode_image(self, payload, sequence, received, size, media_format):
    from PIL import Image

    if media_format not in (1, 2):
      return
    try:
      with Image.open(BytesIO(payload), formats=["PNG" if media_format == 1 else "JPEG"]) as image:
        if image.size != size:
          return
        pixels = image.convert("RGBA").tobytes()
    except (OSError, ValueError, MemoryError, Image.DecompressionBombError):
      return
    self.frame = PhoneMapFrame(sequence, received, *size, rgba=pixels)
    self.sequence, self.last_packet = sequence, received

  def _decode_h264(self, media, payload, received, size):
    if self.hardware_failed or not self.config or size != self.codec_size:
      return
    keyframe = media.flags & 1
    if self.sequence >= 0 and self.sequence + 1 != media.sequence and not keyframe:
      self.waiting_for_keyframe = True
    if self.waiting_for_keyframe and not keyframe:
      return
    try:
      if self.decoder is None:
        self.decoder = self.decoder_factory(*size)
        if self.decoder is None:
          self.hardware_failed = True
          return
      decoded = self.decoder.decode(self.config + payload if keyframe else payload, media.sequence)
    except (OSError, ValueError, HardwareH264DecoderError):
      self.hardware_failed = True
      self.frame = None
      self._close_decoder()
      return
    self.waiting_for_keyframe = False
    self.sequence, self.last_packet = media.sequence, received
    if decoded is not None and (decoded.width, decoded.height) == size:
      self.frame = PhoneMapFrame(decoded.sequence, received, decoded.width, decoded.height, hardware=decoded)


class PhoneMapView:
  def __init__(self):
    self.ingress = self.retiring = None
    self.reset_surface()

  def reset_surface(self):
    self.texture = self.external_texture = self.shader = self.egl_image = self.frame = None
    self.failed_generation = None

  def _clear_image(self):
    if self.external_texture is not None:
      from openpilot.system.ui.lib.egl import destroy_external_texture
      destroy_external_texture(self.external_texture)
      self.external_texture = None
    if self.egl_image is not None:
      from openpilot.system.ui.lib.egl import destroy_egl_image
      destroy_egl_image(self.egl_image)
      self.egl_image = None
    if self.texture is not None:
      rl.unload_texture(self.texture)
      self.texture = None
    self.frame = None

  def deactivate(self):
    self._clear_image()
    if self.shader is not None:
      rl.unload_shader(self.shader)
      self.shader = None
    if self.ingress is not None:
      self.ingress.close()
      self.retiring, self.ingress = self.ingress.thread, None
    self.failed_generation = None

  def draw(self, rect, session, params, now):
    if self.ingress is not None and self.ingress.session != session:
      self.deactivate()
    if not session:
      return False
    if self.retiring is not None and self.retiring.is_alive():
      return False
    if self.ingress is None:
      self.retiring = None
      self.ingress = PhoneMapIngress(session)
      self.ingress.start(params)
    frame = self.ingress.frame
    if frame is None or not 0 <= max(now, time.monotonic()) - frame.received < MAX_FRAME_AGE:
      self._clear_image()
      return False
    if self.frame is not frame and not self._upload(frame):
      self._clear_image()
      return False
    scale = min(rect.width / frame.width, rect.height / frame.height)
    width, height = frame.width * scale, frame.height * scale
    source = rl.Rectangle(0, 0, frame.width, frame.height)
    dest = rl.Rectangle(rect.x + (rect.width - width) * .5, rect.y + (rect.height - height) * .5, width, height)
    if self.egl_image is not None:
      from openpilot.system.ui.lib.egl import use_external_texture
      try:
        rl.begin_shader_mode(self.shader)
        try:
          with use_external_texture(self.external_texture):
            rl.draw_texture_pro(self.texture, source, dest, rl.Vector2(0, 0), 0, rl.WHITE)
            rl.rl_draw_render_batch_active()
        finally:
          rl.end_shader_mode()
      except (OSError, RuntimeError, ValueError) as exc:
        self.failed_generation = frame.hardware.token[0]
        frame.hardware.mark_egl_import_failed(str(exc))
        self._clear_image()
        return False
    else:
      rl.draw_texture_pro(self.texture, source, dest, rl.Vector2(0, 0), 0, rl.WHITE)
    # Keep the current VIDC buffer leased while the shared texture is visible.
    self.frame = frame
    return True

  def _upload(self, frame):
    if frame.hardware is not None:
      return self._upload_hardware(frame)
    data = rl.ffi.from_buffer("const unsigned char[]", frame.rgba)
    if (self.texture is None or self.egl_image is not None
        or (self.texture.width, self.texture.height) != (frame.width, frame.height)):
      self._clear_image()
      image = rl.Image(rl.ffi.cast("void *", data), frame.width, frame.height, 1, rl.PIXELFORMAT_UNCOMPRESSED_R8G8B8A8)
      texture = rl.load_texture_from_image(image)
      if not rl.is_texture_valid(texture):
        return False
      self.texture = texture
      rl.set_texture_filter(texture, rl.TEXTURE_FILTER_BILINEAR)
    else:
      rl.update_texture(self.texture, rl.ffi.cast("void *", data))
    return True

  def _upload_hardware(self, frame):
    from openpilot.system.ui.lib.egl import (
      create_egl_image, create_external_texture, destroy_egl_image, init_egl, set_external_texture_image,
    )

    buffer = frame.hardware
    if self.failed_generation == buffer.token[0]:
      return False
    try:
      if not init_egl() or buffer.stride < frame.width or buffer.uv_offset < buffer.stride * frame.height:
        raise RuntimeError("Naver map EGL buffer unavailable")
      if self.shader is None:
        shader = rl.load_shader_from_memory(EXTERNAL_VERTEX, EXTERNAL_FRAGMENT)
        if not rl.is_shader_valid(shader):
          raise RuntimeError("Naver map external texture shader unavailable")
        self.shader = shader
        sampler = rl.get_shader_location(shader, "mapTexture")
        if sampler < 0:
          raise RuntimeError("Naver map external shader sampler unavailable")
        rl.set_shader_value(shader, sampler, rl.ffi.new("int *", 0), rl.SHADER_UNIFORM_INT)
      if self.external_texture is None:
        self._clear_image()
        self.external_texture = create_external_texture()
        if self.external_texture is None:
          raise RuntimeError("Naver map external texture unavailable")
        # raylib batches the quad with a separate 2D name. Its shader samples
        # the dedicated external target on unit zero instead of this dummy.
        blank = rl.gen_image_color(1, 1, rl.BLACK)
        try:
          self.texture = rl.load_texture_from_image(blank)
        finally:
          rl.unload_image(blank)
        if not rl.is_texture_valid(self.texture):
          self.texture = None
          raise RuntimeError("Naver map quad texture unavailable")
      image = create_egl_image(frame.width, frame.height, buffer.stride, buffer.fd, buffer.uv_offset)
      if image is None:
        raise RuntimeError("Naver map EGL image unavailable")
      try:
        set_external_texture_image(self.external_texture, image)
      except RuntimeError:
        destroy_egl_image(image)
        raise
      if self.egl_image is not None:
        destroy_egl_image(self.egl_image)
      self.egl_image = image
      self.texture.width, self.texture.height = frame.width, frame.height
      return True
    except (OSError, RuntimeError, ValueError) as exc:
      self.failed_generation = buffer.token[0]
      buffer.mark_egl_import_failed(str(exc))
      if self.shader is not None:
        rl.unload_shader(self.shader)
        self.shader = None
      return False
