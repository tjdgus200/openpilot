from contextlib import ExitStack, nullcontext
from io import BytesIO
from types import SimpleNamespace as NS
import unittest  # noqa: TID251 - portable PC navigation regression
from unittest.mock import Mock, patch  # noqa: TID251

from PIL import Image
import cffi
import pyray as rl

from openpilot.selfdrive.ui.onroad.pv5_phone_map import (
  HardwareH264DecoderError, PhoneMapFrame, PhoneMapIngress, PhoneMapView,
)
from openpilot.system.ui.lib import egl


NOW = 100.


def packet(message_type=1, **kwargs):
  fields = dict(schemaVersion=1, sessionId="nav", name="map_main", kind="render", present=True,
                messageType=message_type, width=320, height=180, receivedMonoTimeNanos=int(NOW * 1e9),
                payload=b"annex-b", formatOrReason=2, flags=0, sequence=1)
  fields.update(kwargs)
  if message_type in (2, 3):
    fields["payload"] = b"\x00\x00\x01" + fields["payload"]
    fields["formatOrReason"] = 3
  return NS(**fields)


class TestPhoneMapIngress(unittest.TestCase):
  def test_decodes_a_fresh_jpeg_from_the_matching_session(self):
    image = BytesIO()
    Image.new("RGB", (320, 180), (17, 88, 48)).save(image, "JPEG")
    payload = image.getvalue()
    ingress = PhoneMapIngress("nav")
    ingress.consume(packet(sessionId="prior", payload=payload), NOW)
    ingress.consume(packet(name="crossroad", payload=payload), NOW)
    ingress.consume(packet(payload=payload), NOW + 3.1)
    ingress.consume(packet(payload=payload, width=319), NOW)
    assert ingress.frame is None
    ingress.consume(packet(payload=payload), NOW + .01)
    assert ingress.frame.sequence == 1
    assert len(ingress.frame.rgba) == 320 * 180 * 4
    assert ingress.frame.rgba[3] == 255
    ingress.consume(packet(4, present=False, sequence=2), NOW + .1)
    assert ingress.frame is None

  def test_h264_uses_existing_decoder_only_after_matching_config_and_keyframe(self):
    frame = NS(sequence=3, width=320, height=180)
    decoder = Mock()
    decoder.decode.return_value = frame
    factory = Mock(return_value=decoder)
    ingress = PhoneMapIngress("nav", factory)
    ingress.consume(packet(2, sequence=1, payload=b"config", kind="web_render"), NOW)
    ingress.consume(packet(3, sequence=2, payload=b"inter-frame"), NOW)
    factory.assert_not_called()
    ingress.consume(packet(3, sequence=3, flags=1, payload=b"keyframe"), NOW)
    factory.assert_called_once_with(320, 180)
    decoder.decode.assert_called_once_with(b"\x00\x00\x01config\x00\x00\x01keyframe", 3)
    assert ingress.frame.hardware is frame and ingress.frame.rgba is None
    ingress.consume(packet(3, sequence=5), NOW)
    assert decoder.decode.call_count == 1
    ingress.consume(packet(3, sequence=6, flags=1), NOW)
    assert decoder.decode.call_count == 2
    ingress.consume(packet(4, present=False, sequence=7), NOW)
    decoder.close.assert_called_once()
    assert ingress.frame is None

  def test_missing_native_h264_does_not_trigger_software_decode_or_retry_loop(self):
    factory = Mock(side_effect=HardwareH264DecoderError("unavailable"))
    ingress = PhoneMapIngress("nav", factory)
    ingress.consume(packet(2, sequence=1), NOW)
    ingress.consume(packet(3, sequence=2, flags=1), NOW)
    ingress.consume(packet(3, sequence=3, flags=1), NOW)
    factory.assert_called_once()
    assert ingress.frame is None and ingress.hardware_failed

  def test_clear_and_restarted_h264_sequence_replace_old_frame(self):
    decoder = Mock()
    decoder.decode.side_effect = lambda _, sequence: NS(width=320, height=180, sequence=sequence)
    factory = Mock(return_value=decoder)
    ingress = PhoneMapIngress("nav", factory)
    ingress.consume(packet(2, sequence=50), NOW)
    ingress.consume(packet(3, sequence=51, flags=1), NOW)
    assert ingress.frame.sequence == 51
    new_config = packet(2, sequence=0, receivedMonoTimeNanos=int((NOW + .1) * 1e9))
    ingress.consume(new_config, NOW + .2)
    assert ingress.frame is None
    ingress.consume(packet(3, sequence=1, flags=1, receivedMonoTimeNanos=int((NOW + .3) * 1e9)), NOW + .4)
    assert ingress.frame.sequence == 1
    ingress.consume(packet(4, present=False, sequence=52), NOW + .5)  # older metadata cannot clear the new frame
    assert ingress.frame.sequence == 1
    ingress.consume(packet(4, present=False, sequence=2, receivedMonoTimeNanos=int((NOW + .6) * 1e9)), NOW + .6)
    assert ingress.frame is None

  def test_h264_rejects_unexpected_decoder_dimensions(self):
    decoder = Mock()
    decoder.decode.return_value = NS(width=640, height=360, sequence=2)
    ingress = PhoneMapIngress("nav", Mock(return_value=decoder))
    ingress.consume(packet(2), NOW)
    ingress.consume(packet(3, sequence=2, flags=1), NOW)
    assert ingress.frame is None

  def test_stale_phone_frame_releases_texture_and_allows_fallback(self):
    view = PhoneMapView()
    view.texture = object()
    view.ingress = NS(session="nav", frame=PhoneMapFrame(1, NOW, 320, 180, rgba=b""))
    with patch("openpilot.selfdrive.ui.onroad.pv5_phone_map.rl.unload_texture") as unload:
      assert not view.draw(NS(width=1920, height=1080), "nav", None, NOW + 3.1)
      unload.assert_called_once()
    assert view.texture is None and view.frame is None

  def test_jpeg_map_fills_wide_view_without_cropping_source(self):
    view = PhoneMapView()
    texture = NS(id=4, width=320, height=180)
    frame = PhoneMapFrame(1, NOW, 320, 180, rgba=bytes(320 * 180 * 4))
    view.ingress = NS(session="nav", frame=frame)
    rect = rl.Rectangle(28, 41, 2112, 1032)
    module = "openpilot.selfdrive.ui.onroad.pv5_phone_map"
    with patch(f"{module}.time.monotonic", return_value=NOW), ExitStack() as stack:
      stack.enter_context(patch(f"{module}.rl.load_texture_from_image", return_value=texture))
      stack.enter_context(patch(f"{module}.rl.is_texture_valid", return_value=True))
      stack.enter_context(patch(f"{module}.rl.set_texture_filter"))
      draw = stack.enter_context(patch(f"{module}.rl.draw_texture_pro"))
      assert view.draw(rect, "nav", None, NOW)
    draw.assert_called_once()
    _, source, dest, *_ = draw.call_args.args
    assert (source.x, source.y, source.width, source.height) == (0, 0, 320, 180)
    assert (dest.x, dest.y, dest.width, dest.height) == (28, 41, 2112, 1032)

  def test_hardware_frame_uses_egl_and_releases_selected_map_resources(self):
    view = PhoneMapView()
    image, shader, texture = object(), object(), NS(id=4, width=1, height=1)
    external = NS(name=17)
    buffer = NS(stride=384, uv_offset=384 * 192, fd=8, token=(1, 0))
    frame = PhoneMapFrame(2, NOW, 320, 180, hardware=buffer)
    ingress = NS(session="nav", frame=frame, close=Mock(), thread=None)
    view.ingress = ingress
    gl_name = "openpilot.selfdrive.ui.onroad.pv5_phone_map.rl"
    egl_name = "openpilot.system.ui.lib.egl"
    egl_returns = {
      "init_egl": True,
      "create_egl_image": image,
      "create_external_texture": external,
      "use_external_texture": nullcontext(),
      "set_external_texture_image": None,
      "destroy_external_texture": None,
      "destroy_egl_image": None,
    }
    gl_returns = {
      "load_shader_from_memory": shader,
      "is_shader_valid": True,
      "get_shader_location": 9,
      "set_shader_value": None,
      "unload_shader": None,
      "gen_image_color": object(),
      "unload_image": None,
      "load_texture_from_image": texture,
      "is_texture_valid": True,
      "unload_texture": None,
      "begin_shader_mode": None,
      "end_shader_mode": None,
      "rl_draw_render_batch_active": None,
      "draw_texture_pro": None,
    }
    with ExitStack() as stack:
      egl_calls = {name: stack.enter_context(patch(f"{egl_name}.{name}", return_value=value))
                   for name, value in egl_returns.items()}
      gl_calls = {name: stack.enter_context(patch(f"{gl_name}.{name}", return_value=value))
                  for name, value in gl_returns.items()}
      stack.enter_context(patch("openpilot.selfdrive.ui.onroad.pv5_phone_map.time.monotonic", return_value=NOW))
      rect = rl.Rectangle(28, 41, 2112, 1032)
      assert view.draw(rect, "nav", None, NOW)
      egl_calls['create_egl_image'].assert_called_once_with(320, 180, 384, 8, 384 * 192)
      egl_calls['set_external_texture_image'].assert_called_once_with(external, image)
      egl_calls['use_external_texture'].assert_called_once_with(external)
      gl_calls['get_shader_location'].assert_called_once_with(shader, "mapTexture")
      assert gl_calls['set_shader_value'].call_args.args[2][0] == 0
      assert gl_calls['draw_texture_pro'].call_args.args[0].id == 4 and external.name == 17
      gl_calls['draw_texture_pro'].assert_called_once()
      _, source, dest, *_ = gl_calls['draw_texture_pro'].call_args.args
      assert (source.x, source.y, source.width, source.height) == (0, 0, 320, 180)
      assert (dest.x, dest.y, dest.width, dest.height) == (28, 41, 2112, 1032)
      gl_calls['rl_draw_render_batch_active'].assert_called_once()
      assert view.frame is frame  # keep the VIDC buffer leased through the draw
      view.deactivate()
      egl_calls['destroy_egl_image'].assert_called_once_with(image)
      egl_calls['destroy_external_texture'].assert_called_once_with(external)
      gl_calls['unload_texture'].assert_called_once_with(texture)
      gl_calls['unload_shader'].assert_called_once_with(shader)
      ingress.close.assert_called_once()
    assert view.texture is None and view.shader is None and view.ingress is None and view.frame is None


class TestExternalTexture(unittest.TestCase):
  def setUp(self):
    self.context = object()
    self.gl = Mock()
    self.current_unit = egl.GL_TEXTURE0 + 3
    self.bound = 8
    self.error = 0
    self.gl.glGetIntegerv.side_effect = self._get_integer
    self.gl.glGetError.side_effect = self._drain_error
    self.gl.glGenTextures.side_effect = lambda _, name: name.__setitem__(0, 17)
    self.deleted = []
    self.gl.glDeleteTextures.side_effect = lambda _, name: self.deleted.append(name[0])
    self.state = egl.EGLState(
      initialized=True, ffi=cffi.FFI(), gles_lib=self.gl, NO_CONTEXT=None,
      egl_lib=NS(eglGetCurrentContext=lambda: self.context),
      active_texture=lambda unit: setattr(self, "current_unit", unit),
      bind_texture=Mock(side_effect=lambda _, name: setattr(self, "bound", name)),
      image_target_texture=Mock(),
    )

  def _get_integer(self, pname, output):
    output[0] = self.current_unit if pname == egl.GL_ACTIVE_TEXTURE else self.bound

  def _drain_error(self):
    previous, self.error = self.error, 0
    return previous

  def test_external_name_restores_binding_and_attaches_once(self):
    with patch.object(egl, "_egl", self.state):
      texture = egl.create_external_texture()
      assert texture.name == 17
      assert self.gl.glTexParameteri.call_count == 4
      assert self.bound == 8 and self.current_unit == egl.GL_TEXTURE0 + 3
      egl.set_external_texture_image(texture, egl.EGLImage("image", -1))
      self.state.image_target_texture.assert_called_once_with(egl.GL_TEXTURE_EXTERNAL_OES, "image")
      with egl.use_external_texture(texture):
        assert self.bound == 17 and self.current_unit == egl.GL_TEXTURE0
      assert self.bound == 8 and self.current_unit == egl.GL_TEXTURE0 + 3
      egl.destroy_external_texture(texture)
      assert self.deleted == [17]

  def test_no_current_context_and_configuration_failure(self):
    with patch.object(egl, "_egl", self.state):
      self.context = None
      assert egl.create_external_texture() is None
      self.gl.glGenTextures.assert_not_called()
      self.context = object()
      self.gl.glTexParameteri.side_effect = lambda *args: setattr(self, "error", 0x502)
      assert egl.create_external_texture() is None
      assert self.deleted == [17]
      assert self.bound == 8 and self.current_unit == egl.GL_TEXTURE0 + 3

  def test_foreign_context_cannot_bind_or_delete_this_name(self):
    with patch.object(egl, "_egl", self.state):
      texture = egl.create_external_texture()
      self.context = object()
      with self.assertRaisesRegex(RuntimeError, "context"):
        with egl.use_external_texture(texture):
          self.fail("texture bound using another EGL context")
      egl.destroy_external_texture(texture)
      assert not self.deleted
