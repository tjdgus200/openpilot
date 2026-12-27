"""AR camera selection on the real snapshot and renderer boundaries."""
import json
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest
import hud_protocol as protocol
from test_hud_camera_recovery import builder, fake_clock


def sender(monkeypatch, *, pv5=True, usb=True):
  clock = fake_clock(monkeypatch)
  b, params = builder(monkeypatch, clock)
  b.next_params = clock[0]
  b.road_sender = None
  b.select_radar_context = Mock()
  b.route_traffic = NS(poll=lambda *a: None, close=lambda: None)
  b.camera = NS(latest={'road': 'front', 'wide': 'ultra'}, close=lambda: True)
  b.road_socket = object() if usb else None
  params.update(ClusterHudScreenMode=11, Pv5ArHighQuality=False, Pv5ArWideCamera=False)
  cp = NS(carFingerprint='KIA_PV5' if pv5 else 'other', notCar=False)
  cs = NS(gearShifter='drive', vEgo=10., canValid=True, canTimeout=False)
  b.sm.valid['carParams'] = True
  monkeypatch.setattr(type(b.sm), '__getitem__', lambda self, key: cp if key == 'carParams' else cs)

  # Real SubMaster timestamps the received state inside update(), after the
  # publisher checked its cadence. The state must be assessed after sampling.
  def update(_):
    clock[0] += .005
    b.sm.recv_time['carState'] = clock[0]
  b.sm.update = update

  def snapshot():
    clock[0] = max(clock[0], b.next_send, b.next_params)
    b.sm.logMonoTime['carState'] = round(clock[0] * 1e9)
    return json.loads(b.packet())
  return b, params, snapshot


@pytest.mark.parametrize('usb', [False, True])
def test_wide_jpeg_is_independent_of_hq_and_other_layouts(monkeypatch, usb):
  b, params, snapshot = sender(monkeypatch, usb=usb)
  assert 'Pv5ArWideCamera' not in snapshot()['params']
  params['Pv5ArWideCamera'] = True
  wide = snapshot()
  assert wide['params']['Pv5ArWideCamera'] == 'MQ=='
  assert wide['cameras'] == {'wide': 'ultra'}
  assert 'pv5_ar_hevc' not in wide and 'pv5_ar_wide_hevc' not in wide
  assert b.camera.latest == {'road': 'front', 'wide': 'ultra'}
  params['ClusterHudScreenMode'] = 8
  normal = snapshot()
  assert 'Pv5ArWideCamera' not in normal['params']
  assert normal['cameras'] == b.camera.latest
  assert params['Pv5ArWideCamera'] is True


def test_no_wide_request_on_other_car(monkeypatch):
  _, params, snapshot = sender(monkeypatch, pv5=False)
  params.update(Pv5ArWideCamera=True, Pv5ArHighQuality=True)
  data = snapshot()
  assert 'Pv5ArWideCamera' not in data['params'] and 'pv5_ar_wide_hevc' not in data


def test_renegotiates_hq_on_lens_change_and_separates_wire_keys(monkeypatch, tmp_path):
  b, params, snapshot = sender(monkeypatch)
  params['Pv5ArHighQuality'] = True
  first = snapshot()
  old = b.road_sender
  assert old is not None and first['pv5_ar_hevc'] == old.session
  params['Pv5ArWideCamera'] = True
  second = snapshot()
  assert old.closed and b.road_sender.wide
  assert 'pv5_ar_hevc' not in second and second['pv5_ar_wide_hevc'] == b.road_sender.session
  assert not b.road_displayed and second['cameras'] == {'wide': 'ultra'}
  pub = protocol.Publisher.__new__(protocol.Publisher)
  pub.path, pub.last_sent, pub.road_socket = tmp_path / 'snapshot', 0., object()
  pub.path.write_bytes(protocol.HEADER.pack(second['sent']) + json.dumps(second, separators=(',', ':')).encode())
  assert pub.packet() and pub.road_active
  wide_sender = b.road_sender
  params['Pv5ArWideCamera'] = False
  third = snapshot()
  assert wide_sender.closed and not b.road_sender.wide
  assert 'pv5_ar_wide_hevc' not in third and 'pv5_ar_hevc' in third


def test_panel_never_substitutes_narrow_video_for_missing_wide(monkeypatch):
  import hud_ar
  panel = hud_ar.ArPanel()
  old = panel.video = NS(session=55, close=Mock(), prepare=Mock(return_value=None))
  monkeypatch.setattr(panel.camera, 'prepare', lambda _: False)
  snap = (10., {'params': {'Pv5ArWideCamera': 'MQ=='}, 'pv5_ar_hevc': 55})
  assert panel._picture(snap, 10.) is None
  assert panel.camera.is_wide and panel.video is None
  old.close.assert_called_once_with()
  old.prepare.assert_not_called()
  assert panel._picture((10.1, {'params': {}}), 10.1) is None
  assert not panel.camera.is_wide


@pytest.mark.parametrize('wide', [False, True])
@pytest.mark.parametrize('source_size', [(1344, 760), (1928, 1208)])
def test_panel_draws_whole_hevc_and_jpeg_using_same_source_fit(monkeypatch, wide, source_size):
  import hud_ar

  now, stamp, fid = 10., 9.95, 56
  captured = 100.
  capture = fid, round(captured * 1e9), stamp, *source_size
  texture = NS(id=1)
  panel = hud_ar.ArPanel()
  panel.camera.select_stream(wide)
  panel.camera.texture = texture
  panel.camera.last_frame = ('wide' if wide else 'road'), fid, captured
  panel.camera._display_frame = (fid, stamp, *source_size, wide)
  panel.video = NS(session=55, texture=texture, prepare=Mock(return_value=capture))
  params = {'Pv5ArWideCamera': 'MQ=='} if wide else {}
  stream = 'pv5_ar_wide_hevc' if wide else 'pv5_ar_hevc'
  snap = (now, {'params': params, stream: 55})

  prepare_jpeg = Mock(return_value=True)
  monkeypatch.setattr(panel.camera, 'prepare', prepare_jpeg)
  draw = Mock()
  monkeypatch.setattr(hud_ar.rl, 'draw_texture_pro', draw)
  matched_view = hud_ar.View.for_frame(*source_size, hud_ar.RECT, (.02, -.03, .01),
                                        wide=wide, wide_rpy=(.01, .03, .02))
  road_scene = (object(), matched_view)
  scene = Mock(side_effect=[road_scene, None])
  monkeypatch.setattr(panel.roads, 'scene', scene)

  assert panel._picture(snap, now) is road_scene
  prepare_jpeg.assert_not_called()
  panel.video.prepare.return_value = None
  fallback = panel._picture(snap, now)
  prepare_jpeg.assert_called_once_with(snap)
  assert fallback[0] is None
  assert fallback[1].picture() == matched_view.picture()
  assert scene.call_count == 2
  scene.assert_called_with(capture, hud_ar.RECT, now, wide=wide)

  w, h = source_size
  fitted_w = 480 * w / h
  expected = ((1920 - fitted_w) / 2, 0., fitted_w, 480.)
  for (_, src, dst, *_), encoded_size in zip(
      (call.args for call in draw.call_args_list), (source_size, (384, 240)), strict=True):
    assert (src.x, src.y, src.width, src.height) == (0., 0., *encoded_size)
    assert (dst.x, dst.y, dst.width, dst.height) == pytest.approx(expected, abs=1e-4)
  assert (matched_view.u0, matched_view.v0) == pytest.approx((960., 240.))
