"""End-to-end cereal clock and camera matching at the real HUD receiver."""
import base64
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from hud_ar_road import ArRoadSource


@pytest.mark.parametrize('received', [45., 243.])
def test_ar_remote_cereal_projection_and_stale_reset(received):
  import hud
  from openpilot.cereal import log

  eof = 100_000_000_000
  mono = eof + 30_000_000

  def line(y):
    return dict(x=[2.0 * n for n in range(33)], y=[float(y)] * 33, z=[0.] * 33)

  services = {
    'carParams': dict(carFingerprint='KIA_PV5', notCar=False),
    'carState': dict(vEgo=20.),
    'cameraOdometry': dict(frameId=55, timestampEof=eof, trans=[20., 0., 0.], rot=[0., 0., 0.]),
    'liveCalibration': dict(calStatus='calibrated', height=[1.6], rpyCalib=[0., 0., 0.], wideFromDeviceEuler=[0., .01, 0.]),
    'modelV2': dict(frameId=55, frameIdExtra=94, timestampEof=eof, position=line(0),
                    laneLines=[line(y) for y in (-5.4, -1.8, 1.8, 5.4)], laneLineProbs=[.2, .9, .9, .2]),
    'radarState': dict(mdMonoTime=mono, leadOne=dict(status=True, dRel=27., yRel=.2, vRel=-.5)),
    'longitudinalPlan': dict(modelMonoTime=mono, trafficState=0),
    'carrotNavi': dict(connected=True, sessionId='test', guidanceCurrent=dict(
      distanceM=520, meta=dict(present=True, receivedMonoTimeNanos=eof))),
  }
  events = {name: base64.b64encode(log.Event.new_message(
    logMonoTime=mono, valid=True, **{name: entry}).to_bytes()).decode() for name, entry in services.items()}
  wire = dict(sent=100.1, valid=dict.fromkeys(events, True), alive=dict.fromkeys(events, True),
              received=dict.fromkeys(events, 100.05), mono=dict.fromkeys(events, mono), events=events,
              params={'ClusterHudScreenMode': 'MTE='})
  sm = hud.RemoteSubMaster(tuple(services))
  with patch.object(hud, 'read_snapshot', return_value=(received, wire)):
    sm.update()
  assert sm['carrotNavi'].guidanceCurrent.meta.receivedMonoTimeNanos == round((received - .1) * 1e9)
  road = ArRoadSource()
  road.update(sm, received)
  picture = (55, eof, received - .1, 1928, 1208)
  rect = (0, 0, 1920, 480)
  scene = road.scene(picture, rect, received)
  assert scene is not None and scene[0].lead is not None
  assert scene[0].lead_m == 27
  wide_picture = (94, eof + 7_000_000, received - .093, 1928, 1208)
  wide = road.scene(wide_picture, rect, received, wide=True)
  assert wide is not None and wide[1].focal == 567.0 and wide[0].lead_m == 27
  assert road.scene(picture, rect, received, wide=True) is None
  assert road.scene(wide_picture, rect, received) is None
  with patch.object(hud, 'read_snapshot', return_value=None):
    sm.update()
  road.update(sm, received + .01)
  assert road.scene(picture, rect, received + .01) is None
  assert road.scene(wide_picture, rect, received + .01, wide=True) is None


def test_ar_quality_tracks_the_picture_drawn_and_resets_on_lens_switch(monkeypatch):
  import hud_ar

  panel = hud_ar.ArPanel()
  texture = SimpleNamespace(id=1)
  video = panel.video = SimpleNamespace(session=1, texture=texture, prepare=Mock(), close=Mock())
  camera = panel.camera
  camera.texture = texture
  camera.last_frame = 'road', 56, 100.0
  camera._display_frame = (56, 10.1, 1928, 1208, False)
  prepare = Mock(return_value=False)
  monkeypatch.setattr(camera, 'prepare', prepare)
  drawn = Mock()
  monkeypatch.setattr(hud_ar.rl, 'draw_texture_pro', drawn)
  text = Mock()
  monkeypatch.setattr(hud_ar, '_text', text)
  ui = SimpleNamespace(language='en', _model_call=(42.5, 10.3), _measure_text=Mock(return_value=(520, 16)))
  requested = {'Pv5ArHighQuality': 'MQ=='}

  def render(now, params=requested, session=1):
    frame = panel._picture((now, {'params': params, 'pv5_ar_hevc': session}), now)
    text.reset_mock()
    panel._draw_camera_status(ui, now, 26)
    return frame, ' · '.join(call.args[1] for call in text.call_args_list)

  video.prepare.return_value = 55, 100_000_000_000, 9.95, 1344, 760
  frame, status = render(10.)
  assert frame is not None and frame[0] is None  # Geometry is waiting, but the camera texture was drawn.
  assert status == 'HEVC 1344×760 · ~50 ms · HEVC 5s 100% · COMMA 42.5 ms'
  assert drawn.call_args.args[1].width == 1344
  # Single footer, including when the Jetson status banner has an inset.
  assert text.call_count == 1 and text.call_args.args[2:4] == (274, 443)
  assert text.call_args.args[4] == pytest.approx(16 * 450 / 520)
  prepare.assert_not_called()

  video.prepare.return_value = None
  prepare.return_value = True
  frame, status = render(10.2)
  assert frame is not None
  assert status == 'JPEG 384×240 · ~100 ms · HEVC 5s 50% · COMMA 42.5 ms'
  assert drawn.call_args.args[1].width == 384

  prepare.return_value = False
  assert render(10.3) == (None, 'No camera frame · HEVC 5s 33%')
  assert drawn.call_count == 2
  assert render(10.4, {**requested, 'Pv5ArWideCamera': 'MQ=='}) == (None, 'No camera frame · HEVC 5s 0%')
  video.close.assert_called_once_with()
  assert panel.camera.is_wide and len(panel._camera_draws) == 1
  assert render(10.5, {'Pv5ArWideCamera': 'MQ=='}) == (None, 'No camera frame')
  assert not panel._camera_draws


def test_ar_quality_expires_old_draws_and_bounds_sample_count(monkeypatch):
  import hud_ar

  panel = hud_ar.ArPanel()
  ui = SimpleNamespace(language='ko', _measure_text=Mock(return_value=(375, 18)))
  text = Mock()
  monkeypatch.setattr(hud_ar, '_text', text)
  monkeypatch.setattr(hud_ar, 'CAMERA_SHARE_MAX_DRAWS', 3)
  panel._hq_requested = True

  def render(now, picture=None):
    panel._camera_picture = picture
    text.reset_mock()
    panel._draw_camera_status(ui, now, 0)
    return ' · '.join(call.args[1] for call in text.call_args_list)

  assert render(10., ('HEVC', (1928, 1208), 9.9)) == 'HEVC 1928×1208 · ~100 ms · HEVC 5초 100%'
  assert render(11.) == '영상 없음 · HEVC 5초 50%'
  assert render(15.) == '영상 없음 · HEVC 5초 0%'
  assert len(panel._camera_draws) == 2  # Expired HEVC, but kept the recent missing draw.
  render(15.1, ('HEVC', (1928, 1208), 15.))
  assert render(15.2) == '영상 없음 · HEVC 5초 33%'
  assert len(panel._camera_draws) == 3


@pytest.mark.parametrize('size', [(1344, 760), (1928, 1208)])
def test_side_gradients_cover_only_the_margins_and_are_cached(size):
  import numpy as np
  from hud_ar_road import View
  from hud_ar_scene import BG, W, H, shade

  picture = View.for_frame(*size, (0, 0, W, H)).picture()
  left, _, width, _ = picture
  right = left + width
  points, colors = shade(BG, picture)
  assert shade(BG, picture)[0] is points
  # Opaque triangles are drawn over any projected geometry outside the frame.
  solid = (colors[:, 3] == 255).reshape(-1, 3).all(axis=1)
  edges = points.reshape(-1, 3, 2)[solid]
  for a, b in ((0., left), (right, W)):
    mask = (edges[:, :, 0] >= a - 1e-5).all(axis=1) & (edges[:, :, 0] <= b + 1e-5).all(axis=1)
    strip = edges[mask]
    np.testing.assert_allclose(strip.min(axis=(0, 1)), (a, 0))
    np.testing.assert_allclose(strip.max(axis=(0, 1)), (b, H))
    u, v = strip[:, 1] - strip[:, 0], strip[:, 2] - strip[:, 0]
    assert np.abs(u[:, 0]*v[:, 1] - u[:, 1]*v[:, 0]).sum() / 2 == pytest.approx((b-a)*H)
    assert np.ptp(colors.reshape(-1, 3, 4)[solid][mask][:, :, 2]) > 20
  assert ((edges[:, :, 0] <= left + 1e-5).all(axis=1) | (edges[:, :, 0] >= right - 1e-5).all(axis=1)).all()


@pytest.mark.parametrize('metric,top,mid', [(True, 140, 70), (False, 87, 43)])
def test_speed_gauge_range_is_display_only(monkeypatch, metric, top, mid):
  import hud_ar

  ui = Mock(is_metric=metric, language='ko')
  state = SimpleNamespace(speed_kph=70., display_speed_kph=None, posted_speed_limit_kph=100, external_nav_active=False,
                          cruise_kph=140., cruise_gap=3, cruise_display_state='engaged', road_warning_fallback=None)
  rect, circle, text = Mock(), Mock(), Mock()
  monkeypatch.setattr(hud_ar.rl, 'draw_rectangle', rect)
  monkeypatch.setattr(hud_ar.rl, 'draw_circle', circle)
  monkeypatch.setattr(hud_ar, '_text', text)

  def render():
    text.reset_mock()
    rect.reset_mock()
    circle.reset_mock()
    ui.reset_mock()
    hud_ar._driving(ui, state, 42.)
    return [c.args[1:5] for c in text.call_args_list]

  rows = render()
  assert rows[0] == (str(mid), 270, 90, 148)
  assert (str(top), 231, 211, 64) in rows
  assert (str(top), 480, 289, 22) in rows
  assert rect.call_args_list[0].args[:4] == (60, 255, 420, 9)
  assert rect.call_args_list[1].args[2] == 420
  assert rect.call_args_list[2].args[2] == round(420 * mid / top)
  assert circle.call_args_list[0].args[:3] == (84, 370, 54)
  assert len([c for c in ui._rounded_rect.call_args_list if c.args[-1] == hud_ar.WHITE]) == 3
  assert ui._draw_pv5_stop_motion.call_count == 1

  state.display_speed_kph = 162.
  state.cruise_kph = 151.
  state.posted_speed_limit_kph = None
  rows = render()
  assert rows[0][0] == ('162' if metric else '101')
  assert ('151' if metric else '94', 231, 211, 64) in rows
  assert rect.call_args_list[2].args[2] == 420
  circle.assert_not_called()

  state.display_speed_kph = float('nan')
  state.cruise_kph = 0
  state.cruise_display_state = 'off'
  state.road_warning_fallback = (22, 80, None)
  rows = render()
  assert rows[0][0] == '--' and ('--', 231, 211, 64) in rows
  assert rect.call_args_list[1].args[2] == 0
  assert any(c[0] == '과속방지턱' for c in rows)
  assert not any(c.args[-1] == hud_ar.WHITE for c in ui._rounded_rect.call_args_list)
  circle.assert_not_called()


@pytest.mark.parametrize('media,route,expanded', [(True, False, False), (False, True, False), (False, False, True)])
def test_ev_expands_only_when_no_map_or_route_is_drawn(monkeypatch, media, route, expanded):
  import hud_ar

  panel = hud_ar.ArPanel()
  ui = Mock(language='ko', _navi_media_textures={})
  ui._navi_map_frame_present.return_value = True
  ui._draw_navi_media.return_value = media
  panel.canvas = Mock()
  navi = SimpleNamespace(session_id=1, vehicle=None, status=None, current=None, next=None, route=None)
  dashboard = SimpleNamespace(session_id=1, map_frame_age_ms=120, media=[SimpleNamespace(key=hud_ar.MAP_KEY, present=True)])
  state = SimpleNamespace(vehicle_navi_turn=None, navi_dashboard=dashboard, external_nav_active=True, cruise_display_state='off')
  monkeypatch.setattr(hud_ar, 'navigation_for_display', lambda *_: navi)
  monkeypatch.setattr(hud_ar, 'draw_route', Mock(return_value=route))
  monkeypatch.setattr(hud_ar.rl, 'clear_background', Mock())
  for f in ('_driving', '_navigation', '_text', 'draw_ev'):
    monkeypatch.setattr(hud_ar, f, Mock())
  monkeypatch.setattr(panel, '_picture', Mock(return_value=None))
  monkeypatch.setattr(panel, '_draw_camera_status', Mock())
  panel.draw(ui, state, (False, False), None, None, None, 42., 0)
  hud_ar.draw_ev.assert_called_once_with(ui, None, True, 0, expanded=expanded)
  assert hud_ar.draw_route.call_count == int(not media)
  assert panel.canvas.draw.call_count == int(route)
  ui._draw_driving_popup.assert_called_once()
