from types import SimpleNamespace as NS

import pytest

from openpilot.cereal import messaging
from openpilot.common.pv5_nav_advisory import pv5_position
from openpilot.selfdrive.navigation import helpers
from openpilot.selfdrive.carrot import pv5_map_gps as m
from openpilot.selfdrive.carrot.tests.test_gps_source_integration import context as gps_context  # noqa: F401
from openpilot.selfdrive.carrot.tests.test_pv5_carrot_navi_serv import _serv


@pytest.fixture
def context(gps_context):  # noqa: F811
  _, sm, clock = gps_context
  return _serv(), sm, clock
from openpilot.selfdrive.ui.onroad.pv5_navigation_state import NavigationDisplayState


def test_pv5_raw_206_to_route_with_loss_and_device_fallback(context, monkeypatch):  # noqa: F811
  from opendbc.car.hyundai.pv5_oem_navi import Pv5OemNavi
  from opendbc.car.hyundai.tests.test_pv5_convenience import packet
  from openpilot.selfdrive.carrot.tests.test_carrot_navi_route_bridge import _man
  from opendbc.car import structs
  serv, sm, clock = context
  serv._pv5_nav_auto = True
  gps = sm['gpsLocation']
  gps.hasFix = False
  gps.latitude, gps.longitude, gps.bearingDeg = 45., 90., 60.
  gps.horizontalAccuracy = 4.
  nav = Pv5OemNavi()
  monkeypatch.setattr(m, 'boot_time_ns', lambda: int((clock[0]+7)*1e9))
  monkeypatch.setattr(helpers.time, 'monotonic_ns', lambda: int(clock[0]*1e9))
  for i in range(6):
    clock[0] = 10 + .2 * i
    sm.recv_time = dict.fromkeys(sm, clock[0])
    gps.unixTimestampMillis = 10000 + 200 * i
    gps.hasFix = i >= 3
    cs = sm['carState'] = structs.CarState.new_message(canValid=True, gearShifter='drive')
    frames = [packet(i*2, speed=0)] if i < 5 else [(0x374, bytes(8), 0)]
    nav.update([(m.boot_time_ns(), frames)], NS(bus=0), cs)
    if i == 5:
      cs.canTimeout = True
    serv.bearing = serv._update_gps(0., sm, 'gpsLocation')
    assert serv.position_source == ('none', 'none', 'vehicle', 'vehicle', 'hybrid', 'device')[i]
    if i == 2:
      assert serv.vpPosPointLat == 45. and serv.vpPosPointLon == 90. and serv.bearing == 60.
      man = _man()
      serv.active_carrot = 2
      serv.autoNaviSpeedDecelRate = 1.5
      man.carrot_serv = serv
      man.navi_points = [(90., 45.), (90.01, 45.)]
      man.navi_points_start_index = 0
      man.navi_points_active = man.navd_active = True
      man.sm = sm
      assert man.carrot_navi_route(pv5=True)[0]
      clock[0] += .46
      assert man.carrot_navi_route(pv5=True) == ([], [], 300)
      assert man.navi_points_start_index == 0
  gps.hasFix = False
  serv._update_gps(0., sm, 'gpsLocation')
  assert serv.position_source == 'none' and serv.vpPosPointLat == 0.


def fix(t, *, offset=0., accuracy=4., heading=0., speed=0., lifetime=1.6):
  return m.Sample(37 + offset / m.METRES, 127, heading, speed, t, accuracy, lifetime)


def test_blend_matches_times_and_uses_earliest_expiry():
  f = m.MapGPS().choose(10, fix(9.5, speed=10), fix(10, offset=7, speed=10, lifetime=.45))
  assert f['source'] == m.BLEND and 5 < (f['latitude']-37)*m.METRES < 7
  assert f['stamp'] == 9500000000 and f['until'] == 10450000000


@pytest.mark.parametrize('dev,car,winner', [
  (fix(10, accuracy=20), fix(10), m.VEHICLE), (fix(10), fix(10, accuracy=25), m.DEVICE),
  (fix(10), fix(10, offset=22, accuracy=8), m.DEVICE), (fix(8), fix(10), m.VEHICLE),
  (fix(10), None, m.DEVICE), (None, None, m.UNAVAILABLE),
  (fix(10, speed=15), fix(10, heading=60, speed=15), m.DEVICE)])
def test_source_selection(dev, car, winner):
  assert m.MapGPS().choose(10, dev, car)['source'] == winner


def test_scale_switch_hysteresis_and_teleport():
  s = m.MapGPS()
  assert s.choose(10, fix(10), fix(10, offset=10, accuracy=3))['source'] == m.VEHICLE
  assert s.choose(10.2, fix(10.2), fix(10.2, offset=10, accuracy=5))['source'] == m.VEHICLE
  assert s.choose(10.4, fix(10.4), fix(10.4, offset=10, accuracy=10))['source'] == m.DEVICE
  assert s.choose(10.6, None, fix(10.6, offset=150))['source'] == m.UNAVAILABLE


def test_track_repeat_does_not_renew_and_freeze_is_rejected():
  track = m.Track()
  assert track.check(fix(1, speed=10), 1, 10, 1) is None
  assert track.check(fix(1.2, speed=10, offset=2), 1.2, 10, 2)
  assert track.check(fix(1.4, speed=10, offset=2), 1.4, 10, 2).stamp == 1.2
  assert track.check(fix(3, speed=10, offset=2), 3, 10, 2) is None
  track = m.Track()
  for i in range(6):
    candidate = track.check(fix(1 + i*.2, speed=10), 1 + i*.2, 10, i)
  assert candidate is None


@pytest.mark.parametrize('bad', [fix(10, speed=40), fix(10, heading=360), fix(10, offset=float('nan')),
                                 fix(10, offset=150), fix(11), fix(10, accuracy=0)])
def test_invalid_or_implausible(bad):
  track = m.Track()
  track.check(fix(9.8), 9.8, 0, 1)
  assert track.check(bad, 10, 0, 2) is None


def test_live_pair_feeds_shared_position(context, monkeypatch):  # noqa: F811
  serv, sm, clock = context
  serv._pv5_nav_auto = True
  sm['carState'].canValid = True
  sm['carState'].gearShifter = 'drive'
  gps = sm['gpsLocation']
  gps.horizontalAccuracy = 4.
  gps.unixTimestampMillis = 10000
  monkeypatch.setattr(m, 'boot_time_ns', lambda: int((clock[0]+7)*1e9))
  for i in range(3):
    clock[0] = 10 + .2 * i
    sm.recv_time = dict.fromkeys(sm, clock[0])
    gps.unixTimestampMillis += 200
    sm['carState'].vehicleGps = dict(sampleMonoTime=m.boot_time_ns(), latitude=38.00003, longitude=128.,
                                      valid=True, pv5Can206=True, headingValid=True, speed=0., headingDeg=180., ageHint=1)
    serv._update_gps(0., sm, 'gpsLocation')
  assert serv.position_source == 'hybrid' and 38 < serv.vpPosPointLat < 38.00003
  assert serv.pv5_position_until == pytest.approx(10850000000, abs=2)
  serv._gps_sources().put('phone', 36., 126., 0., 0., 10.)
  serv._update_gps(0., sm, 'gpsLocation')
  assert serv.position_source == 'phone' and serv.vpPosPointLat == 36.
  serv._gps_sources().remove('phone')
  gps.horizontalAccuracy = 80.
  serv._update_gps(0., sm, 'gpsLocation')
  assert serv.position_source == 'vehicle' and serv.vpPosPointLat == 38.00003
  sm['carState'].canValid = False
  serv._update_gps(0., sm, 'gpsLocation')
  assert serv.position_source == 'none' and serv.pv5_position_until == 1
  serv._pv5_nav_auto = False
  serv._update_gps(0., sm, 'gpsLocation')
  assert serv.pv5_position_until == 0 and serv.position_source == 'device'


def test_shared_schema_freshness_and_legacy(monkeypatch):
  msg = messaging.new_message('carrotMan')
  c = msg.carrotMan
  assert pv5_position(c, 10, True) == (False, None)
  c.positionMonoTime = 10000000000
  c.pv5PositionUntil = 10450000000
  c.positionSource, c.positionHeadingValid, c.positionFixMonoTime = 'vehicle', True, c.positionMonoTime
  c.xPosLat, c.xPosLon = 37., 127.
  assert pv5_position(c, 10, True)[1][:3] == (37, 127, 0)
  assert pv5_position(c, 10, False) == (True, None)
  assert pv5_position(c, 10.46, True) == (True, None)
  sm = type('SM', (dict,), {})(carrotMan=c)
  sm.seen = dict.fromkeys(['carrotNavi','navInstructionCarrot','navRoute'], False)
  sm.seen['carrotMan'] = True
  sm.valid, sm.recv_time = {'carrotMan': True}, {'carrotMan': 10.}
  view = NavigationDisplayState()
  monkeypatch.setattr(helpers.time, 'monotonic', lambda: 10.)
  assert helpers.navigation_position(sm).latitude == 37.
  assert view.sample(sm, 10., 800, 400).marker == (400., 256., 0.)
  monkeypatch.setattr(helpers.time, 'monotonic', lambda: 10.46)
  assert helpers.navigation_position(sm) is None
  assert view.sample(sm, 11., 800, 400).marker is None
