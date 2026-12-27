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
  ui = SimpleNamespace(language='en', _model_call=(42.5, 10.3), _rounded_rect=Mock())
  requested = {'Pv5ArHighQuality': 'MQ=='}

  def render(now, params=requested, session=1):
    frame = panel._picture((now, {'params': params, 'pv5_ar_hevc': session}), now)
    panel._draw_camera_status(ui, now, 26)
    return frame, text.call_args.args[1]

  video.prepare.return_value = 55, 100_000_000_000, 9.95, 1344, 760
  frame, status = render(10.)
  assert frame is not None and frame[0] is None  # Geometry is waiting, but the camera texture was drawn.
  assert status == 'HEVC 1344×760 · Capture age ~50 ms · HEVC 5s 100% · COMMA 42.5 ms'
  assert drawn.call_args.args[1].width == 1344
  assert ui._rounded_rect.call_args.args[:4] == (90, 38, 580, 32)
  prepare.assert_not_called()

  video.prepare.return_value = None
  prepare.return_value = True
  frame, status = render(10.2)
  assert frame is not None
  assert status == 'JPEG 384×240 · Capture age ~100 ms · HEVC 5s 50% · COMMA 42.5 ms'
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
  ui = SimpleNamespace(language='ko', _rounded_rect=Mock())
  text = Mock()
  monkeypatch.setattr(hud_ar, '_text', text)
  monkeypatch.setattr(hud_ar, 'CAMERA_SHARE_MAX_DRAWS', 3)
  panel._hq_requested = True

  def render(now, picture=None):
    panel._camera_picture = picture
    panel._draw_camera_status(ui, now, 0)
    return text.call_args.args[1]

  assert render(10., ('HEVC', (1928, 1208), 9.9)) == 'HEVC 1928×1208 · 캡처 경과 ~100 ms · HEVC 5초 100%'
  assert render(11.) == '영상 없음 · HEVC 5초 50%'
  assert render(15.) == '영상 없음 · HEVC 5초 0%'
  assert len(panel._camera_draws) == 2  # Expired HEVC, but kept the recent missing draw.
  render(15.1, ('HEVC', (1928, 1208), 15.))
  assert render(15.2) == '영상 없음 · HEVC 5초 33%'
  assert len(panel._camera_draws) == 3
