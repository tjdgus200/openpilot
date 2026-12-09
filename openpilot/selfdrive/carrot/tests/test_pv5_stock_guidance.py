import time
from types import SimpleNamespace as NS

import pytest

from openpilot.cereal import messaging
from openpilot.selfdrive.carrot import carrot_serv
from openpilot.selfdrive.carrot.pv5_stock_guidance import StockTurn
from openpilot.selfdrive.carrot.tests.test_carrot_navi_route_bridge import _man
from openpilot.selfdrive.carrot.tests.test_vehicle_speed_camera_control import _car_state
from openpilot.selfdrive.navigation.helpers import navigation_input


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


def test_route_generation_source_precedence_and_repeated_same_turn(monkeypatch):
  man = _man()
  monkeypatch.setattr(man, "_mapbox_guidance_pending", lambda: False)
  sent = []
  man.pm = NS(send=lambda name, msg: sent.append(msg.navRoute.to_dict()))
  first = _read()
  man._select_navigation_route(None, first)
  gen = man.nav_route_id
  assert sent[-1]["pv5VehicleGuidance"] and not sent[-1]["coordinates"]
  man._select_navigation_route(None, _read(vehicleNaviTurnDistance=120.))
  assert man.nav_route_id == gen
  man._select_navigation_route(None, _read(raw_stamp=40_100_000_000, vehicleNaviTurnDistance=500.))
  assert man.nav_route_id != gen
  man.external_active = True
  man._select_navigation_route(None, first)
  assert not sent[-1]["pv5VehicleGuidance"] and man.last_vehicle_turn is None
  man.external_active = False
  monkeypatch.setattr(man, "_mapbox_guidance_pending", lambda: True)
  man._select_navigation_route(None, first)
  assert not sent[-1]["pv5VehicleGuidance"]
  monkeypatch.setattr(man, "_mapbox_guidance_pending", lambda: False)
  man._select_navigation_route(None, first)
  assert sent[-1]["pv5VehicleGuidance"]
  man._select_navigation_route(None)
  assert not sent[-1]["pv5VehicleGuidance"] and man.last_vehicle_turn is None


def test_saved_and_temporary_destinations_keep_priority_while_waiting_for_a_route(tmp_path):
  class FileParams:
    def __init__(self, path):
      self.path = path
      path.mkdir()

    def get_param_path(self):
      return str(self.path)

    def get(self, key):
      try:
        return (self.path / key).read_bytes()
      except FileNotFoundError:
        return None

  man = _man()
  man.sm = NS(alive={'navInstruction': False}, valid={'navInstruction': False})
  man.params = FileParams(tmp_path / 'saved')
  man.params_memory = FileParams(tmp_path / 'temporary')
  man.destination_watches = man.mapbox_destination = None
  assert not man._mapbox_guidance_pending()
  for store, key in ((man.params, 'NavDestination'), (man.params_memory, 'NavDestinationTemporary')):
    dest = store.path / key
    dest.write_bytes(b'pending')
    assert man._mapbox_guidance_pending()
    dest.unlink()
    assert not man._mapbox_guidance_pending()
  # A temporarily unreadable key must not leak the OEM route into a Mapbox session.
  busy = man.params.path / 'NavDestination'
  busy.mkdir()
  assert man._mapbox_guidance_pending()
  busy.rmdir()
  assert not man._mapbox_guidance_pending()
  man.sm.alive['navInstruction'] = man.sm.valid['navInstruction'] = True
  assert man._mapbox_guidance_pending()
  for watch in man.destination_watches:
    watch.close()


def test_publication_preserves_control_outputs_and_drives_n16_vector(monkeypatch):
  class Params:
    def __init__(self, *_args): pass
    def get(self, key): return "main_ko" if key == "LanguageSetting" else "0"
    def get_int(self, key): return 0
    def get_float(self, key): return 0.
    def get_bool(self, key): return key == "Pv5StockRouteGuidance"

  monkeypatch.setattr(carrot_serv, "Params", Params)
  service = carrot_serv.CarrotServ()
  monkeypatch.setattr(service, "_update_carrot_navi", lambda sm: False)
  monkeypatch.setattr(service, "_update_gps", lambda *args: 0.)
  class SM(dict):
    alive = dict(carState=True, selfdriveState=True, navInstruction=False)
    valid = dict(carState=True, selfdriveState=True, navInstruction=False)
  sm = SM(carState=_car_state(speed_limit=0), selfdriveState=NS(distanceTraveled=0.))
  sent = {}
  pm = NS(send=lambda name, event: sent.update({name:event}))
  def update(turn=None):
    service.update_navi("", sm, pm, 200., [], [], 200., "gpsLocationExternal", stock_turn=turn, route_id=717)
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
  assert not sent["navInstructionCarrot"].navInstructionCarrot.pv5VehicleRouteId
