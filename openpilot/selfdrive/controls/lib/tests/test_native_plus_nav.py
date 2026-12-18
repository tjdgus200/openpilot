"""Exercise the actual Carrot producer and consumer without native IPC."""
import ast
import math
from pathlib import Path
from types import SimpleNamespace as NS
import unittest

from openpilot.selfdrive.carrot.carrot_man_input import CARROT_MAN_TIMEOUT, get_fresh_carrot_man
from openpilot.selfdrive.carrot import carrot_man_input


def source(name, production_directory):
  adjacent = Path(__file__).with_name(name)
  return adjacent if adjacent.is_file() else production_directory / name


def load_nodes(path, body, **namespace):
  exec(compile(ast.Module(body=body, type_ignores=[]), str(path), 'exec'), namespace)
  return namespace


CARROT = Path(carrot_man_input.__file__).resolve().parent
producer_path = source('carrot_serv.py', CARROT)
producer_tree = ast.parse(producer_path.read_text(encoding='utf-8'))
carrot_serv = next(node for node in producer_tree.body if isinstance(node, ast.ClassDef) and node.name == 'CarrotServ')
update_navi = next(node for node in carrot_serv.body if isinstance(node, ast.FunctionDef) and node.name == 'update_navi')
producer = next(node for node in producer_tree.body if isinstance(node, ast.FunctionDef) and node.name == '_model_plus_navigation')
curve = next(node for node in carrot_serv.body if isinstance(node, ast.FunctionDef) and node.name == 'calculate_current_speed')

# Include the production arbitration and publication statements without setting
# up GPS, live Params, sockets or Cap'n Proto for the surrounding service.
def assigns(node, name):
  return isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id == name for target in node.targets)


start = next(i for i, node in enumerate(update_navi.body) if assigns(node, 'event_speed_sources'))
end = next(i for i, node in enumerate(update_navi.body) if assigns(node, 'left_spd_sec'))
publish = next(node for node in update_navi.body if isinstance(node, ast.If) and
               any(isinstance(item, ast.Attribute) and item.attr == 'modelPlusNavKph' for item in ast.walk(node)))
producer_ns = load_nodes(producer_path, [producer, curve], math=math)
consumer_path = source('native_plus_nav.py', CARROT.parent / 'controls/lib')
consumer_tree = ast.parse(consumer_path.read_text(encoding='utf-8'))
limit_fn = next(node for node in consumer_tree.body if isinstance(node, ast.FunctionDef) and node.name == 'navigation_limit')
navigation_limit = load_nodes(consumer_path, [limit_fn], math=math, CARROT_MAN_TIMEOUT=CARROT_MAN_TIMEOUT,
                              get_fresh_carrot_man=get_fresh_carrot_man)['navigation_limit']


class SubMaster(dict):
  def __init__(self, nav, now_ns):
    super().__init__(carrotMan=nav, carState=NS(vEgo=25., vCruise=100.))
    self.seen = {'carrotMan': True}
    self.alive = {'carrotMan': True}
    self.valid = {'carrotMan': True}
    self.recv_time = {'carrotMan': now_ns * 1e-9}
    self.logMonoTime = {'carrotMan': now_ns}


def publish_nav(*, sdi=250., stock=250., bump=250., school=250., section=250., road=None,
                gas=False, gas_override=False, fresh=True, decel=1.2, pv5=True, posted=True, stock_road=False):
  calls = []
  def gas_floor(_cs, speed, source, *_args):
    calls.append(source)
    return (92., 'gas') if gas_override else (speed, source)

  serv = NS(_pv5_nav_auto=pv5, _pv5_vehicle_navi_allowed=pv5 and fresh,
            _apply_speed_source_gas_floor=gas_floor, autoNaviSpeedDecelRate=decel, nRoadLimitSpeed=road or 30,
            turnSpeedControlMode=2, autoCurveSpeedLowerLimit=10., mapTurnSpeedFactor=1.,
            xDistToTurn=20., debugText='')
  msg = NS(carrotMan=NS())
  result = load_nodes(
    producer_path, [*update_navi.body[start:end], publish], **producer_ns, self=serv, msg=msg,
    CS=NS(gasPressed=gas), v_ego_kph=90., road_speed_limit_changed=False,
    atc_desired=18., atc_desired_next=21., sdi_speed=sdi, sdi_source='cam',
    vehicle_camera_speed=stock, vehicle_bump_speed=bump, vehicle_school_zone_speed=school,
    vehicle_section_zone_speed=section, limit_speed=200. if road is None else road,
    road_limit_enabled=road is not None, posted_limit=(road or 0) if posted else 0,
    car_state_fresh=fresh, stock_road_limit=stock_road, vturn_speed=12., route_speed=16.,
  )
  return msg.carrotMan, result['source'], calls


class NativePlusNavigationTest(unittest.TestCase):
  NOW_NS = 10_000_000_000

  def test_producer_preserves_legacy_winner_and_selects_navigation_minimum(self):
    for options, expected in (
        ({'sdi': 55.}, 55), ({'stock': 35.}, 35), ({'bump': 25.}, 25), ({'school': 30.}, 30),
        ({'section': 85.}, 85), ({'road': 90.}, 90), ({'road': 200.}, 200),
        ({'sdi': 58., 'stock': 49., 'section': 54.}, 49), ({}, 0)):
      with self.subTest(options=options):
        nav, winner, calls = publish_nav(**options)
        self.assertEqual((winner, calls), ('vturn', ['vturn']))
        self.assertEqual(nav.modelPlusNavKph, expected)
        self.assertEqual(nav.modelPlusNavDecel, 1.2 if expected else 0.)

  def test_producer_keeps_single_gas_override_and_rejects_invalid_profile(self):
    for options in ({'gas': True}, {'gas_override': True}, {'decel': float('nan')}, {'decel': 0.}):
      with self.subTest(options=options):
        nav, _, calls = publish_nav(sdi=45., **options)
        self.assertEqual(len(calls), 1)
        self.assertEqual((nav.modelPlusNavKph, nav.modelPlusNavDecel), (0, 0.))
    nav, _, _ = publish_nav(sdi=45., fresh=False)
    self.assertFalse(hasattr(nav, 'modelPlusNavKph'))
    nav, _, _ = publish_nav(sdi=45., decel=3.)
    self.assertEqual(nav.modelPlusNavDecel, 2.)

  def test_other_vehicle_publishes_qualified_caps_under_existing_policy(self):
    for options, expected in (
        ({'sdi': 55.}, 55), ({'stock': 45., 'section': 60.}, 45),
        ({'road': 60.}, 60), ({'road': 60., 'posted': False, 'stock_road': True}, 60),
        ({'road': 60., 'posted': False}, 0), ({'sdi': 55., 'gas_override': True}, 0), ({}, 0)):
      with self.subTest(options=options):
        nav, _, calls = publish_nav(pv5=False, **options)
        self.assertEqual(nav.modelPlusNavKph, expected)
        self.assertEqual(len(calls), 1)
    nav, _, _ = publish_nav(pv5=False, sdi=55., fresh=False)
    self.assertFalse(hasattr(nav, 'modelPlusNavKph'))

  def test_existing_approach_curve_and_speed_error(self):
    far = producer_ns['calculate_current_speed'](None, 250., 50., 4., 1.2)
    near = producer_ns['calculate_current_speed'](None, 20., 50., 4., 1.2)
    self.assertGreater(far, near)
    self.assertEqual(near, 50.)
    nav, _, _ = publish_nav(sdi=near)
    sm = SubMaster(nav, self.NOW_NS)
    self.assertEqual(navigation_limit(sm, self.NOW_NS, 1.), (50, -1.2))
    sm['carState'].vEgo = 50. * .9 / 3.6 + .25
    self.assertAlmostEqual(navigation_limit(sm, self.NOW_NS, .9)[1], -.25)
    sm['carState'].vEgo = 50. / 3.6 - .5
    self.assertAlmostEqual(navigation_limit(sm, self.NOW_NS, 1.1)[1], .5)

  def test_stale_and_non_restrictive_caps_are_inactive(self):
    for field, value in (
        ('seen', False), ('alive', False), ('valid', False),
        ('recv_time', 8.999), ('recv_time', 10.001),
        ('logMonoTime', 8_999_000_000), ('logMonoTime', self.NOW_NS + 1)):
      with self.subTest(field=field, value=value):
        sm = SubMaster(NS(modelPlusNavKph=50, modelPlusNavDecel=1.2), self.NOW_NS)
        getattr(sm, field)['carrotMan'] = value
        self.assertEqual(navigation_limit(sm, self.NOW_NS, 1.), (0, math.inf))
    for nav in (NS(), NS(modelPlusNavKph=60, modelPlusNavDecel=1.2),
                NS(modelPlusNavKph=70, modelPlusNavDecel=1.2), NS(modelPlusNavKph=50, modelPlusNavDecel=math.inf)):
      sm = SubMaster(nav, self.NOW_NS)
      sm['carState'].vCruise = 60.
      self.assertEqual(navigation_limit(sm, self.NOW_NS, .9), (0, math.inf))

  def test_consumer_clamps_wild_decel_without_altering_stop_state(self):
    sm = SubMaster(NS(modelPlusNavKph=40, modelPlusNavDecel=5.), self.NOW_NS)
    self.assertEqual(navigation_limit(sm, self.NOW_NS, 1.), (40, -2.))
    sm['carState'].vEgo = 0.
    self.assertEqual(navigation_limit(sm, self.NOW_NS, 1.), (40, 40. / 3.6))


if __name__ == '__main__':
  unittest.main()
