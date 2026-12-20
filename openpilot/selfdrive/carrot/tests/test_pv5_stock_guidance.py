import time
from types import SimpleNamespace as NS

import pytest

from openpilot.cereal import messaging
from openpilot.selfdrive.carrot import pv5_carrot_serv as carrot_serv
from openpilot.selfdrive.carrot.carrot_navi_control import CarrotNaviReader, parse_carrot_navi_control
from openpilot.selfdrive.carrot.pv5_stock_guidance import StockTurn
from openpilot.selfdrive.carrot.tests.test_carrot_navi_route_bridge import _man
from openpilot.selfdrive.carrot.tests.test_pv5_vehicle_speed_camera_control import _car_state
from openpilot.selfdrive.navigation.pv5_commands import navigation_input


def _read(raw_stamp=40_000_000_000, boot=40_200_000_000, mono=10_200_000_000, **fields):
  values = dict(canValid=True, canTimeout=False, vehicleNaviTurnValid=True, vehicleNaviTurnInfo=2,
                vehicleNaviTurnDisplayType=0x43, vehicleNaviTurnDistance=150., vehicleNaviTurnMonoTime=raw_stamp)
  values.update(fields)
  return StockTurn.read(NS(**values), boot, mono)


def test_clock_conversion_preserves_source_age_across_suspend_and_republication():
  turn = _read()
  again = _read(boot=40_950_000_000, mono=10_950_000_000)
  assert turn.stamp == again.stamp == 10_000_000_000
  assert again.continues(turn)
  assert _read(boot=42_000_000_000) is None
  assert _read(boot=39_999_999_999) is None


@pytest.mark.parametrize("fields", [
  dict(canTimeout=True), dict(canValid=False), dict(vehicleNaviTurnValid=False), dict(vehicleNaviTurnInfo=-1),
  dict(vehicleNaviTurnDistance=float("nan")), dict(vehicleNaviTurnDistance=-1.),
])
def test_bad_input_emits_no_turn(fields):
  assert _read(**fields) is None


@pytest.mark.parametrize(("code","icon","kind","side"), [
  (1,0x46,"turn","left"), (1,0x47,"turn","slight left"), (2,0x43,"turn","right"),
  (3,0x41,"fork","left"), (4,0x42,"fork","right"), (4,0xa4,"off ramp","right"),
  (4,0xa1,"on ramp","right"), (6,0xb2,"notification","straight"), (7,0x48,"turn","uturn"),
  (8,0x70,"arrive","straight"), (9,0x54,"continue","straight")])
def test_instruction_schema_and_unknown_next_direction(code, icon, kind, side):
  turn = _read(vehicleNaviTurnInfo=code, vehicleNaviTurnDisplayType=icon)
  instruction = messaging.new_message("navInstructionCarrot").navInstructionCarrot
  turn.populate(instruction, 123, "ko")
  assert instruction.pv5VehicleRouteId == 123 and instruction.pv5VehicleMonoTime == turn.stamp
  assert (instruction.maneuverType, instruction.maneuverModifier, instruction.maneuverDistance) == (kind, side, 150.)
  assert len(instruction.allManeuvers) == 1 and len(instruction.lanes) == 0
  assert instruction.timeRemaining == instruction.distanceRemaining == 0


def _v2_data(now_ns, *, turn=False, route=False, cancelled=False, cancel_ns=None, age_ns=0, session_id="phone"):
  stamp = now_ns - age_ns
  return {
    "schemaVersion": 1, "connected": True, "sessionId": session_id,
    "guidanceCurrent": {"meta": {"present": turn, "sequence": 1, "receivedMonoTimeNanos": stamp}, "turnType": 13},
    "route": {"meta": {"present": route, "sequence": 1, "receivedMonoTimeNanos": stamp},
              "polyline": [{"latitude": 37.5, "longitude": 127.1}, {"latitude": 37.6, "longitude": 127.2}] if route else []},
    "navigationStatus": {"meta": {"present": cancelled, "sequence": 2, "receivedMonoTimeNanos": cancel_ns or now_ns},
                         "guidanceActive": False, "routePresent": False},
  }


def _v2(now_ns, **kwargs):
  return parse_carrot_navi_control(_v2_data(now_ns, **kwargs))


def test_pv5_route_generation_tracks_actual_navigation(monkeypatch):
  man = _man()
  man.carrot_serv._external_navigation_connected = lambda: False
  man.carrot_serv.legacy_destination_changed_ns = 0
  monkeypatch.setattr(man, "_mapbox_has_guidance", lambda _: False)
  sent = []
  man.pm = NS(send=lambda name, msg: sent.append(msg.navRoute.to_dict()))
  first = _read()
  now = time.monotonic_ns()
  man.external_active = True
  man.route_source.mapbox = ((37.1, 127.1), (37.2, 127.2))  # cached with no live instruction
  man._select_navigation_route(_v2(now), first, pv5=True, now_ns=now)
  assert sent[-1]["pv5VehicleGuidance"] and not sent[-1]["coordinates"]
  generation = man.nav_route_id
  man._select_navigation_route(_v2(now), _read(vehicleNaviTurnDistance=120.), pv5=True, now_ns=now)
  assert man.nav_route_id == generation
  man._select_navigation_route(_v2(now, route=True), first, pv5=True, now_ns=now)
  assert not sent[-1]["pv5VehicleGuidance"] and len(sent[-1]["coordinates"]) == 2
  assert man.nav_route_id != generation and man.last_vehicle_turn is None
  generation = man.nav_route_id
  man._select_navigation_route(_v2(now, route=True, session_id="reconnected"), first, pv5=True, now_ns=now)
  assert man.nav_route_id != generation
  man._select_navigation_route(_v2(now, route=True, cancelled=True), first, pv5=True, now_ns=now)
  assert sent[-1]["pv5VehicleGuidance"] and man.last_vehicle_turn == first
  man._select_navigation_route(_v2(now, route=True, age_ns=30_000_000_000), first, pv5=True, now_ns=now)
  assert sent[-1]["pv5VehicleGuidance"]
  monkeypatch.setattr(man, "_mapbox_has_guidance", lambda _: True)
  man._select_navigation_route(_v2(now), first, pv5=True, now_ns=now)
  assert not sent[-1]["pv5VehicleGuidance"] and len(sent[-1]["coordinates"]) == 2
  man._select_navigation_route(_v2(now), first)
  assert not sent[-1]["pv5VehicleGuidance"] and sent[-1]["coordinates"] == []


def test_pv5_legacy_route_only_is_bounded_without_heartbeat(monkeypatch):
  man = _man()
  man.carrot_serv._external_navigation_connected = lambda: False
  man.carrot_serv.legacy_destination_changed_ns = 0
  monkeypatch.setattr(man, "_mapbox_has_guidance", lambda _: False)
  stamp = time.monotonic_ns()
  man.route_source.set_legacy(((37.1, 127.1), (37.2, 127.2)), stamp)
  man._select_navigation_route(None, _read(), pv5=True, now_ns=stamp)
  assert man.route_source.selected[0] == "external"
  man.carrot_serv.legacy_destination_changed_ns = stamp + 1
  man._select_navigation_route(None, _read(), pv5=True, now_ns=stamp + 1)
  assert man.route_source.selected[0] == "vehicle"
  man.route_source.set_legacy(((37.3, 127.3), (37.4, 127.4)), stamp + 2)
  man._select_navigation_route(None, _read(), pv5=True, now_ns=stamp + 2)
  assert man.route_source.selected[0] == "external"
  man._select_navigation_route(None, _read(), pv5=True, now_ns=stamp + 30_000_000_002)
  assert man.route_source.selected[0] == "vehicle"


def test_legacy_route_line_survives_only_continuous_current_tbt(monkeypatch):
  man = _man()
  man.carrot_serv._external_navigation_connected = lambda: False
  man.carrot_serv.legacy_destination_changed_ns = 0
  monkeypatch.setattr(man, "_mapbox_has_guidance", lambda _: False)
  stamp = time.monotonic_ns()
  route = ((37.1, 127.1), (37.2, 127.2))
  man.route_source.set_legacy(route, stamp)
  man.external_active = True
  for elapsed in range(0, 41, 4):
    man._select_navigation_route(None, _read(), pv5=True, phone_turn=True, now_ns=stamp + elapsed * 1_000_000_000)
    assert man.route_source.selected[1] == route
  man._select_navigation_route(None, _read(), pv5=True, now_ns=stamp + 41_000_000_000)
  assert man.route_source.selected[0] == "vehicle"
  man._select_navigation_route(None, _read(), pv5=True, phone_turn=True, now_ns=stamp + 42_000_000_000)
  assert man.route_source.selected[:2] == ("external", ())


def test_late_legacy_tbt_does_not_revive_expired_route_line(monkeypatch):
  man = _man()
  man.carrot_serv._external_navigation_connected = lambda: False
  man.carrot_serv.legacy_destination_changed_ns = 0
  monkeypatch.setattr(man, "_mapbox_has_guidance", lambda _: False)
  stamp = time.monotonic_ns()
  man.route_source.set_legacy(((37.1, 127.1), (37.2, 127.2)), stamp)
  man._select_navigation_route(None, _read(), pv5=True, now_ns=stamp)
  man._select_navigation_route(None, _read(), pv5=True, now_ns=stamp + 30_000_000_000)
  assert man.route_source.selected[0] == "vehicle"
  man._select_navigation_route(None, _read(), pv5=True, phone_turn=True, now_ns=stamp + 38_000_000_000)
  assert man.route_source.selected[:2] == ("external", ())


def test_publication_preserves_control_outputs_and_drives_n16_vector(monkeypatch):
  class Params:
    def __init__(self, *_args): pass
    def get(self, key): return "main_ko" if key == "LanguageSetting" else "0"
    def get_int(self, key): return 0
    def get_float(self, key): return 0.
    def get_bool(self, key): return False

  monkeypatch.setattr(carrot_serv, "Params", Params)
  service = carrot_serv.CarrotServ()
  monkeypatch.setattr(service, "_update_carrot_navi", lambda sm: False)
  monkeypatch.setattr(service, "_update_gps", lambda *args: 0.)
  class SM(dict):
    alive = dict(carState=True, selfdriveState=True, navInstruction=False)
    valid = dict(carState=True, selfdriveState=True, navInstruction=False)
    recv_time = dict(carState=time.monotonic())
  sm = SM(carState=_car_state(speed_limit=0), selfdriveState=NS(distanceTraveled=0.))
  sm['carState'].canValid, sm['carState'].canTimeout = True, False
  sent = {}
  pm = NS(send=lambda name, event: sent.update({name:event}))
  def update(turn=None):
    service.update_navi("", sm, pm, 200., [], [], 200., "gpsLocationExternal", stock_turn=turn, route_id=717, nav_owner="vehicle" if turn is not None else None)
    return sent["carrotMan"].carrotMan
  before = update().to_dict()
  assert not sent["navInstructionCarrot"].valid
  now = time.monotonic_ns()
  turn = _read(mono=now, boot=now, raw_stamp=now)
  after = update(turn).to_dict()
  for key in ("xTurnInfo", "atcType", "desiredSpeed", "desiredSource", "xDistToTurn"):
    assert before[key] == after[key]
  inst = sent["navInstructionCarrot"].navInstructionCarrot
  assert sent["navInstructionCarrot"].valid and inst.pv5VehicleRouteId == 717 and inst.maneuverPrimaryText == "우회전"
  vector = navigation_input(inst.allManeuvers, 0., filter_n16_maneuvers=True)
  assert vector[10] == 1 and vector[-1] == 1.5
  update(_read(mono=1_000_000_000))
  assert not sent["navInstructionCarrot"].valid
  service.active_count = 20
  update(turn)
  assert sent["navInstructionCarrot"].navInstructionCarrot.pv5VehicleRouteId == 717


@pytest.fixture
def automatic_speed_service(monkeypatch):
  class Params:
    def __init__(self, *_args): pass
    def get(self, key): return "0"
    def get_int(self, key):
      return {
        "VehicleSpeedCameraControlMode": 1, "AutoNaviSpeedCtrlMode": 2,
        "AutoNaviSpeedSafetyFactor": 100, "AutoNaviSpeedDecelRate": 100,
        "AutoNaviSpeedCtrlEnd": 5, "AutoNaviCountDownMode": 2,
        "AutoRoadSpeedLimitOffset": 0,
      }.get(key, 0)
    def get_float(self, key): return 0.
    def get_bool(self, key): return False

  monkeypatch.setattr(carrot_serv, "Params", Params)
  service = carrot_serv.CarrotServ()
  monkeypatch.setattr(service, "_update_carrot_navi", lambda sm: False)
  monkeypatch.setattr(service, "_update_gps", lambda *args: 0.)
  class SM(dict):
    alive = dict(carState=True, selfdriveState=True, navInstruction=False)
    valid = dict(carState=True, selfdriveState=True, navInstruction=False)
    recv_time = dict(carState=time.monotonic())
  sm = SM(carState=_car_state(), selfdriveState=NS(distanceTraveled=0.))
  sm['carState'].canValid, sm['carState'].canTimeout = True, False
  sent = {}
  pm = NS(send=lambda name, event: sent.update({name: event}))
  def update(owner='external', phone_turn=False, phone_geometry=False):
    service.update_navi("", sm, pm, 200., [], [], 300., "gpsLocationExternal", nav_owner=owner,
                        phone_turn=phone_turn, phone_geometry=phone_geometry)
    return sent["carrotMan"].carrotMan
  update()
  return service, sm, update, sent


@pytest.mark.parametrize(("phone_kph", "phone_dist", "oem_kph", "oem_dist", "source", "target", "distance"), [
  (80, 500, 45, 25, "hda", 45, 25),
  (35, 45, 50, 300, "cam", 35, 45),
  (80, 30, 35, 90, "hda", 35, 90),  # Farther camera requests a lower approach speed.
])
def test_pv5_merges_coherent_camera_candidates(automatic_speed_service, phone_kph, phone_dist, oem_kph, oem_dist,
                                                source, target, distance):
  service, sm, update, _ = automatic_speed_service
  sm['carState'].speedLimit, sm['carState'].speedLimitDistance = oem_kph, oem_dist
  service.update(dict(nSdiType=0, nSdiSpeedLimit=phone_kph, nSdiDist=phone_dist))
  state = update()
  assert (state.desiredSource, state.decelCameraTargetKph, state.decelCameraDistanceM) == (source, target, distance)
  assert (state.xSpdLimit, state.xSpdDist) == (phone_kph, phone_dist)
  assert service.speed_countdown_distance_last == distance


def test_pv5_legacy_idle_heartbeat_does_not_renew_sdi_or_turn(automatic_speed_service, monkeypatch):
  service, sm, update, sent = automatic_speed_service
  now = time.monotonic_ns()
  sm['carState'].speedLimit, sm['carState'].speedLimitDistance = 45, 25
  service.update(dict(nSdiType=0, nSdiSpeedLimit=30, nSdiDist=30, nTBTTurnType=13, nTBTDist=200),
                 road_guidance_received_ns=now)
  assert service.phone_guidance_fresh(None, now)
  assert update(phone_turn=True).desiredSource == "cam"
  assert sent["navInstructionCarrot"].valid
  later = now + 6_000_000_000
  monkeypatch.setattr(carrot_serv.time, "monotonic_ns", lambda: later)
  sm.recv_time['carState'] = later * 1e-9
  service.update(dict(latitude=37., longitude=127., accuracy=2.))
  assert not service.phone_guidance_fresh(None, later)
  out = update(phone_turn=False)
  assert out.desiredSource == "hda" and out.xSpdType == -1
  assert not sent["navInstructionCarrot"].valid
  sm['carState'].canTimeout = True
  assert update().desiredSource != "hda"


def test_v2_turn_expiry_and_cancel_use_original_receipt(automatic_speed_service):
  service, _, _, _ = automatic_speed_service
  now = time.monotonic_ns()
  assert service.phone_guidance_fresh(_v2(now, turn=True), now)
  assert not service.phone_guidance_fresh(_v2(now, turn=True, age_ns=6_000_000_000), now)
  assert not service.phone_guidance_fresh(_v2(now, turn=True, cancelled=True), now)


def test_v2_cancel_remains_effective_after_status_changes(automatic_speed_service):
  service, _, _, _ = automatic_speed_service
  class SM(dict):
    alive = valid = {'carrotNavi': True}
  now = time.monotonic_ns()
  sm = SM(carrotNavi=_v2_data(now, turn=True, route=True, cancelled=True))
  reader = CarrotNaviReader()
  assert not service.phone_guidance_fresh(reader.read(sm), now)
  sm['carrotNavi'] = _v2_data(now, turn=True, route=True)
  assert not service.phone_guidance_fresh(reader.read(sm), now)
  sm['carrotNavi'] = _v2_data(now + 1, turn=True, route=True)
  assert service.phone_guidance_fresh(reader.read(sm), now + 1)


def test_phone_geometry_publishes_neutral_input_and_clears_on_route_loss(automatic_speed_service):
  _, _, update, sent = automatic_speed_service
  update(phone_geometry=True)
  event = sent["navInstructionCarrot"]
  assert event.valid and event.navInstructionCarrot.pv5VehicleRouteId == 0
  assert not event.navInstructionCarrot.allManeuvers
  assert not navigation_input(event.navInstructionCarrot.allManeuvers, 0., filter_n16_maneuvers=True).any()
  update(phone_geometry=False)
  assert not sent["navInstructionCarrot"].valid


def test_non_pv5_idle_phone_preserves_existing_vehicle_camera_gate(automatic_speed_service):
  service, sm, update, _ = automatic_speed_service
  sm['carState'].speedLimit, sm['carState'].speedLimitDistance = 45, 25
  update(owner=None)
  service.update(dict(nSdiType=0, nSdiSpeedLimit=30, nSdiDist=30, nTBTTurnType=13, nTBTDist=200))
  service.update(dict(latitude=37., longitude=127., accuracy=2.))
  out = update(owner=None)
  assert out.desiredSource != "hda" and out.xSpdType == out.xTurnInfo == -1


def test_pv5_camera_warning_cannot_become_posted_road_limit(automatic_speed_service, monkeypatch):
  service, sm, update, _ = automatic_speed_service
  sm['carState'].speedLimit, sm['carState'].speedLimitDistance = 50, 25
  state = update(owner="vehicle")
  assert (state.desiredSource, state.decelCameraTargetKph, state.postedSpeedLimitKph, state.nRoadLimitSpeed) == ("hda", 50, 0, 0)
  now = time.monotonic_ns()
  service.update(dict(nRoadLimitSpeed=40), road_guidance_received_ns=now)
  service.update(dict(nTBTTurnType=13, nTBTDist=100), road_guidance_received_ns=now)
  state = update()
  assert (state.desiredSource, state.postedSpeedLimitKph, state.nRoadLimitSpeed) == ("road", 40, 40)
  later = now + 3_000_000_000
  monkeypatch.setattr(carrot_serv.time, "monotonic_ns", lambda: later)
  sm.recv_time['carState'] = later * 1e-9
  state = update()
  assert (state.desiredSource, state.postedSpeedLimitKph, state.nRoadLimitSpeed) == ("hda", 0, 0)


def test_pv5_legacy_road_sign_sdi_and_tbt_records_update_independently(automatic_speed_service):
  service, _, update, sent = automatic_speed_service
  now = time.monotonic_ns()
  service.update(dict(nSdiType=0, nSdiSpeedLimit=30, nSdiDist=30, nTBTTurnType=13, nTBTDist=200),
                 road_guidance_received_ns=now)
  service.update(dict(nRoadLimitSpeed=65), road_guidance_received_ns=now + 1)
  state = update(phone_turn=True)
  assert (state.postedSpeedLimitKph, state.xSpdLimit, state.xTurnInfo) == (65, 30, 2)
  assert sent["navInstructionCarrot"].valid
  service.update(dict(nRoadLimitSpeed=70, nSdiType=0, nSdiSpeedLimit=60, nSdiDist=100),
                 road_guidance_received_ns=now + 2)
  state = update(phone_turn=True)
  assert (state.postedSpeedLimitKph, state.xSpdLimit, state.xTurnInfo) == (70, 60, 2)
  service.update(dict(nTBTTurnType=-1), road_guidance_received_ns=now + 3)
  state = update(phone_turn=True)
  assert (state.xSpdLimit, state.xTurnInfo) == (60, -1)
  assert not sent["navInstructionCarrot"].valid

  service.update(dict(goalPosX=127., goalPosY=37., nTBTTurnType=13, nTBTDist=200), road_guidance_received_ns=now + 4)
  assert service.phone_guidance_fresh(None, now + 4)
  service.update(dict(goalPosX=127.1, goalPosY=37.1), road_guidance_received_ns=now + 5)
  assert not service.phone_guidance_fresh(None, now + 5)
