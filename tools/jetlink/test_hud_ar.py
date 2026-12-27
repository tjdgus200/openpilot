"""End-to-end cereal clock and camera matching at the real HUD receiver."""
import base64
from unittest.mock import patch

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
