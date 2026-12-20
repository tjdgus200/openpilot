"""PV5 ACC preview, including the real planner handoff with synthetic sensor inputs."""
import ast
import math
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

from openpilot.selfdrive.controls.lib import pv5_far_radar as far
from openpilot.selfdrive.controls.lib.cutin_predecel import apply_cutin_predecel_accel_limit


class Messages(dict):
  pass


def inputs(i, *, prob=.2, corner=False, moving=0., action=-1., start=150., coverage=170.):
  t = 1_000_000_000 + i*50_000_000
  d = start - (25.-moving)*.05*i
  def line(y):
    return NS(x=[0., 10., 30., coverage], y=[y]*4)
  front = NS(radarSource='frontRadar', trackId=32, measured=True, dRel=d, yRel=0., vRel=moving-25., yvRel=0.,
             pv5InMyLane=1, pv5InMyLaneMonoTime=t, trackState=2, pv5MissCount=0, pv5Substate=3)
  points = [front]
  if corner:
    points.append(NS(**{**vars(front), 'radarSource': 'corner235', 'trackId': 80}))
  errors = NS(canError=False, radarFault=False, wrongConfig=False, radarUnavailableTemporary=False)
  a = NS(prob=prob, x=[d+1.52], y=[0.], v=[moving])
  sm = Messages(
    modelV2=NS(frameId=i, timestampEof=t, position=line(0.), action=NS(desiredAcceleration=action),
               meta=NS(desire='none', laneChangeState='off', hardBrakePredicted=False),
               leadsV3=[a, NS(prob=.01), NS(prob=.01)], laneLines=[line(-5.), line(-1.8), line(1.8), line(5.)],
               laneLineProbs=[.2, .99, .99, .2], laneLineStds=[1., .1, .1, 1.]),
    radarState=NS(mdMonoTime=t, leadOne=NS(status=False), leadTwo=NS(status=False),
                  pv5LeadAmbiguous=False, radarErrors=errors),
    liveTracks=NS(points=points, pv5FrontScanMonoTime=t, errors=errors),
    carControl=NS(longActive=True), controlsState=NS(forceDecel=False, longControlState='pid'),
    selfdriveState=NS(enabled=True, experimentalMode=False),
    carState=NS(vEgo=25., vCruise=104., steeringAngleDeg=0., canValid=True, canTimeout=False, gasPressed=False,
                brakePressed=False, softHoldActive=0, standstill=False, cruiseState=NS(standstill=False),
                parkingBrake=False, brakeHoldActive=False, carrotCruise=0, gearShifter='drive', stockAeb=False,
                stockFcw=False, leftBlinker=False, rightBlinker=False))
  sm.valid = dict.fromkeys(sm, True)
  sm.alive = dict.fromkeys(sm, True)
  sm.logMonoTime = dict.fromkeys(sm, t+10_000_000)
  return sm, t+20_000_000


def series(n=36, *, base=.4, change=None, **kwargs):
  gate = far.FarRadarApproach(0.)
  result = []
  for i in range(n):
    sm, now = inputs(i, **kwargs)
    if change:
      change(sm, i)
    result.append(gate.limit(sm, now, base))
  return result


class TestFarRadar(unittest.TestCase):
  def test_default_and_platform_scope(self):
    cp = dict(carFingerprint='KIA_PV5', brand='hyundai', openpilotLongitudinalControl=True, notCar=False,
              passive=False, radarUnavailable=False, radarDelay=0.)
    cfg = dict(Pv5FarRadarApproach=True, Pv5LongitudinalAssist=True, EnableRadarTracks=1)
    def create(config, **opts):
      return far.create_far_radar(NS(**(cp | opts)), NS(get_bool=config.get, get_int=config.get))
    for mode in (1, 2, 3):
      self.assertIsInstance(create(cfg | {'EnableRadarTracks': mode}), far.FarRadarApproach)
    for mode in (-2, -1, 0, 4):
      self.assertIsNone(create(cfg | {'EnableRadarTracks': mode}))
    self.assertIsNone(far.create_far_radar(NS(carFingerprint='KIA_PV5'), None))
    for key in cfg:
      self.assertIsNone(create(cfg | {key: 0}))
    for opts in (dict(carFingerprint='other'), dict(brand='other'), dict(notCar=True), dict(passive=True),
                 dict(radarUnavailable=True), dict(openpilotLongitudinalControl=False), dict(radarDelay=math.nan)):
      self.assertIsNone(create(cfg, **opts))

  def test_no_vision_single_return_is_only_observed(self):
    for lane in (1, 2):
      def empty_road(sm, i):
        sm['liveTracks'].points[0].pv5InMyLane = lane
      self.assertEqual(series(prob=.01, change=empty_road), [.4]*36)

  def test_blind_pair_can_only_trim_acceleration(self):
    for speed in (0., 1.):
      out = series(prob=.01, corner=True, moving=speed)
      self.assertEqual(out[:10], [.4]*10)
      self.assertAlmostEqual(out[10], .35)
      self.assertEqual(min(out), 0.)
    def bad(sm, i):
      sm['liveTracks'].points[1].vRel += 5.
    self.assertEqual(series(prob=.01, corner=True, change=bad), [.4]*36)

  def test_weak_vision_after_radar_dwell(self):
    def late(sm, i):
      sm['modelV2'].leadsV3[0].prob = .01 if i < 12 else .22 if i < 48 else .65
    out = series(50, change=late)
    self.assertEqual(out[:14], [.4]*14)
    self.assertAlmostEqual(out[14], .35)
    self.assertEqual(out[47], 0.)
    self.assertAlmostEqual(out[48], .05)
    self.assertAlmostEqual(out[49], .10)
    self.assertLessEqual(max(abs(a-b) for a, b in zip(out, out[1:])), .050001)

  def test_model_and_stronger_camera_braking_preserved(self):
    self.assertEqual(min(series(action=.8)), 0.)
    self.assertEqual(min(series(action=-.2)), 0.)
    self.assertEqual(series(moving=22.), [.4]*36)
    self.assertEqual(series(moving=12., corner=True, prob=.01), [.4]*36)
    self.assertEqual(series(base=-1.4), [-1.4]*36)
    self.assertEqual(series(base=.4, start=115.), [.4]*36)

  def test_corner_replays_and_dropouts(self):
    def held(sm, i):
      if i % 2:
        sm['liveTracks'].points[1].dRel += 1.25
    def lost(sm, i):
      if i >= 25:
        sm['liveTracks'].points.clear()
    self.assertEqual(series(prob=.01, corner=True, change=held), [.4]*36)
    out = series(change=lost)
    self.assertEqual(out[24], 0.)
    self.assertAlmostEqual(out[25], .05)
    self.assertEqual(out[32:], [.4]*4)

  def test_ambiguous_or_inconsistent_target(self):
    def close(sm, i):
      p = sm['liveTracks'].points[0]
      sm['liveTracks'].points.append(NS(**{**vars(p), 'trackId': 35, 'dRel': 55.}))
    def speed(sm, i):
      sm['modelV2'].leadsV3[0].v[0] = 23.29
    def swapped(sm, i):
      sm['liveTracks'].points[0].trackId += i//8
    def partial(sm, i):
      sm['modelV2'].laneLines[1].x[-1] = 40.
    for fault in (close, speed, swapped, partial):
      self.assertEqual(series(change=fault), [.4]*36)

  def test_vetoes_after_confirmation(self):
    for topic, attr, value in (
      ('carState', 'gasPressed', True), ('carState', 'brakePressed', True), ('carState', 'stockAeb', True),
      ('carState', 'stockFcw', True), ('carState', 'canTimeout', True), ('carState', 'gearShifter', 'park'),
      ('carState', 'brakeHoldActive', True), ('carState', 'steeringAngleDeg', math.nan),
      ('carState', 'softHoldActive', True), ('carState', 'leftBlinker', True), ('carState', 'vEgo', .2),
      ('carControl', 'longActive', False), ('controlsState', 'longControlState', 'stopping'),
      ('controlsState', 'forceDecel', True), ('selfdriveState', 'enabled', False),
      ('selfdriveState', 'experimentalMode', True), ('radarState', 'pv5LeadAmbiguous', True),
      ('radarState', 'leadOne', NS(status=True)), ('radarState', 'leadTwo', NS(status=True)),
      ('modelV2', 'timestampEof', 0),
      ('liveTracks', 'pv5FrontScanMonoTime', 0),
    ):
      def change(sm, i):
        if i == 25:
          setattr(sm[topic], attr, value)
      with self.subTest(topic=topic, attribute=attr):
        out = series(30, change=change)
        self.assertEqual(out[24], 0.)
        self.assertEqual(out[25:], [.4]*5)

  def test_track_loss_discards_target_and_releases_scalar_only(self):
    for attr, value in (('pv5MissCount', 1), ('pv5InMyLane', 255), ('trackState', 1), ('pv5Substate', 255),
                        ('pv5InMyLaneMonoTime', 0), ('yRel', 2.), ('vRel', math.nan), ('dRel', 90.)):
      def change(sm, i):
        if i == 25:
          setattr(sm['liveTracks'].points[0], attr, value)
      with self.subTest(attribute=attr):
        out = series(36, change=change)
        self.assertEqual(out[24], 0.)
        self.assertAlmostEqual(out[25], .05)
        self.assertEqual(out[32:], [.4]*4)

  def test_discontinuity_never_confirms(self):
    def fault(sm, i):
      if i % 7 == 0:
        sm['modelV2'].frameId = 0
    self.assertEqual(series(change=fault), [.4]*36)

  def test_service_health_and_time(self):
    for topic in inputs(0)[0]:
      for name, value in [('valid', False), ('alive', False), ('logMonoTime', 0), ('logMonoTime', 10**13)]:
        def change(sm, i):
          getattr(sm, name)[topic] = value
        self.assertEqual(series(14, change=change), [.4]*14)


class TestOpenEndedFarRange(unittest.TestCase):
  def run_preview(self, plus, start, *, change=None, frames=20, coverage=300., **kwargs):
    gate = far.FarRadarApproach(0., plus=plus)
    results = []
    for i in range(frames):
      sm, now = inputs(i, start=start, coverage=coverage, **kwargs)
      sm.logMonoTime['liveTracks'] = sm['modelV2'].timestampEof
      if change:
        change(sm)
      limited = gate.limit(sm, now, .4)
      slot = gate.previous.slot if gate.previous is not None else None
      results.append((limited, gate.ceiling, slot))
    return results

  def test_standard_carrot_retains_160_metre_acquisition_ceiling(self):
    self.assertEqual(self.run_preview(False, 192., coverage=192.), [(.4, None, None)] * 20)
    self.assertEqual(self.run_preview(False, 160.01, frames=1)[0], (.4, None, None))
    self.assertEqual(self.run_preview(False, 160., frames=1)[0][2], 32)

  def test_synthetic_extended_geometry_acquires_above_former_cutoffs(self):
    plus = True
    for start in (170., 205., 270.):
      with self.subTest(plus=plus, start=start):
        out = self.run_preview(plus, start)
        self.assertEqual(out[9], (.4, None, 32))
        limited, ceiling, slot = out[10]
        self.assertEqual(slot, 32)
        self.assertAlmostEqual(limited, 0.)
        self.assertAlmostEqual(ceiling, -.05)

  def test_nearest_supported_front_slot_is_selected(self):
    def other_slots(sm):
      points = sm['liveTracks'].points
      near = points[0]
      points[:] = [NS(**(vars(near) | {'trackId': 32, 'dRel': near.dRel+35.})),
                   NS(**(vars(near) | {'trackId': 48, 'dRel': near.dRel+25.})),
                   NS(**(vars(near) | {'trackId': 63}))]
    plus = True
    with self.subTest(plus=plus):
      out = self.run_preview(plus, 200., change=other_slots)
      self.assertEqual(out[-1][2], 63)
      self.assertEqual(out[-1][0], 0.)

  def test_in_range_coverage_is_still_required(self):
    def short_path(sm):
      sm['modelV2'].position.x[-1] = 175.

    def short_lane(sm):
      sm['modelV2'].laneLines[2].x[-1] = 175.

    plus = True
    for change in (short_path, short_lane):
      with self.subTest(plus=plus, change=change.__name__):
        self.assertEqual(self.run_preview(plus, 205., change=change), [(.4, None, None)]*20)

  def test_production_geometry_endpoint_is_inclusive(self):
    plus = True
    with self.subTest(plus=plus):
      out = self.run_preview(plus, 192., coverage=192.)
      self.assertEqual(out[0][2], 32)
      self.assertLess(out[10][0], .4)
      out = self.run_preview(plus, 192.01, coverage=192.)
      self.assertEqual(out[0], (.4, None, None))
      self.assertEqual(out[10], (.4, None, 32))
      self.assertLess(out[11][0], .4)

  def test_conflicts_beyond_former_scan_cutoff(self):
    def conflict(source, slot, gap):
      def change(sm):
        points = sm['liveTracks'].points
        near = points[0]
        points.append(NS(**(vars(near) | {'radarSource': source, 'trackId': slot, 'dRel': near.dRel+gap})))
      return change

    plus = True
    for source, slot, gap in (('frontRadar', 63, 11.), ('corner235', 80, 8.)):
      with self.subTest(plus=plus, source=source):
        out = self.run_preview(plus, 168., coverage=192., change=conflict(source, slot, gap))
        self.assertEqual(out, [(.4, None, None)]*20)

  def test_far_radar_quality_is_still_required(self):
    def reject(attr, value):
      def change(sm):
        setattr(sm['liveTracks'].points[0], attr, value)
      return change

    plus = True
    for attr, value in (('measured', False), ('pv5MissCount', 1), ('pv5InMyLane', 255),
                        ('pv5Substate', 255), ('pv5InMyLaneMonoTime', 0), ('trackId', 64)):
      with self.subTest(plus=plus, attr=attr):
        out = self.run_preview(plus, 205., change=reject(attr, value))
        self.assertEqual(out, [(.4, None, None)]*20)
    with self.subTest(plus=plus, attr='trackState'):
      out = self.run_preview(plus, 205., change=reject('trackState', 1))
      self.assertTrue(all(limited == .4 and ceiling is None for limited, ceiling, _ in out))

  def test_acquisition_threshold_and_continuation_floor(self):
    for plus in (False, True):
      with self.subTest(plus=plus):
        self.assertEqual(self.run_preview(plus, 119.99), [(.4, None, None)]*20)
        out = self.run_preview(plus, 120., frames=34)
        self.assertEqual(out[0][2], 32)
        self.assertEqual(out[10][2], 32)
        self.assertEqual(out[32][2], 32)
        self.assertEqual(out[32][0], 0.)
        self.assertIsNone(out[33][2])
        self.assertAlmostEqual(out[33][0], 0. if plus else .05)


class PlannerHandoff(unittest.TestCase):
  def setUp(self):
    # Exercise the production update through set_accel_limits without IPC or the native solver.
    path = Path(far.__file__).with_name('longitudinal_planner.py')
    cls = next(n for n in ast.parse(path.read_text(encoding='utf-8')).body if getattr(n, 'name', '') == 'LongitudinalPlanner')
    fns = [n for n in cls.body if getattr(n, 'name', '') in ('far_radar_limit', 'update')]
    self.clock = NS(monotonic_ns=lambda: 1)
    env = dict(time=self.clock, np=math, CV=NS(KPH_TO_MS=1/3.6), V_CRUISE_MAX=145., V_CRUISE_UNSET=255.,
               LongCtrlState=NS(off='off'), ACCEL_MAX=2., A_CRUISE_MIN=-2., get_future_curvature=lambda *_: 0.,
               limit_accel_in_turns=lambda *a, **kw: list(a[2]), get_cutin_predecel_accel_limit=lambda _: None,
               apply_cutin_predecel_accel_limit=apply_cutin_predecel_accel_limit)
    exec(compile(ast.Module(body=fns, type_ignores=[]), str(path), 'exec'), env)
    self.apply, self.update = env['far_radar_limit'], env['update']
    self.plan = NS(far_radar=far.FarRadarApproach(0.), control_mode=1, reset_decel_timer=0, fcw=False,
                   output_should_stop=False, mpc=NS(mode='acc', source='cruise', last_solve_ok=True, crash_cnt=0),
                   dt=.05, coasting_param_time=0., longitudinal_assist=None, CP=NS(openpilotLongitudinalControl=True),
                   a_desired=0., v_desired_filter=NS(update=lambda v: v), parse_model=lambda _: (0., 0., 0., 0., 1.),
                   update_lead_tracks=lambda _: (0, 0))
    self.plan.far_radar_limit = lambda *a: self.apply(self.plan, *a)
    self.carrot = NS(prepare_control_active=False, atc_active=False, lane_change_active=False, soft_hold_active=False,
                     xState=NS(name='cruise'), v_cruise=28., leadAccelResponse=0., mode='acc', get_carrot_accel=lambda _: .4)
    self.carrot.update = lambda *_: self.carrot.v_cruise*3.6

  def run_to_mpc(self, i):
    class BeforeSolve(Exception):
      pass
    def stop(*args):
      raise BeforeSolve
    captured = []
    self.plan.mpc.set_accel_limits = lambda *a: captured.extend(a)
    self.plan.mpc.set_cur_state = stop
    self.plan.coasting_param_time = 0.
    sm, now = inputs(i)
    self.clock.monotonic_ns = lambda: now
    sm['controlsState'].curvature = sm['controlsState'].desiredCurvature = 0.
    sm['carControl'].orientationNED = []
    sm['carState'].vCluRatio = 1.
    with self.assertRaises(BeforeSolve):
      self.update(self.plan, sm, self.carrot)
    return captured

  def test_ceiling_handoff_and_existing_continuity(self):
    self.assertEqual(self.run_to_mpc(0), [-2., .4])
    for i in range(1, 20):
      limits = self.run_to_mpc(i)
    self.assertEqual(limits, [-2., 0.])
    self.plan.a_desired = .35
    self.assertAlmostEqual(self.run_to_mpc(20)[1], .30)
    self.plan.a_desired = 0.
    self.carrot.v_cruise = 17.5
    self.assertEqual(self.run_to_mpc(21), [-2., .4])
    self.assertEqual(self.plan.v_cruise_kph, 63.)
    self.assertIsNone(self.plan.far_radar.ceiling)

  def test_disabled_and_camera_parity(self):
    for target in (17.5, 28.):
      self.carrot.v_cruise = target
      self.plan.far_radar = None if target > 25. else far.FarRadarApproach(0.)
      for i in range(30):
        self.assertEqual(self.run_to_mpc(i), [-2., .4])
        self.assertEqual(self.plan.v_cruise_kph, target*3.6)

  def test_other_modes_and_priority(self):
    sm, _ = inputs(0)
    for obj, key, value in ((self.plan, 'control_mode', 2), (self.plan, 'control_mode', 3),
                            (self.plan, 'output_should_stop', True), (self.plan, 'fcw', True),
                            (self.plan.mpc, 'mode', 'blended'), (self.plan.mpc, 'source', 'lead0'),
                            (self.plan.mpc, 'source', 'e2e'), (self.plan.mpc, 'last_solve_ok', False),
                            (self.carrot, 'prepare_control_active', True), (self.carrot, 'soft_hold_active', True)):
      original = getattr(obj, key)
      setattr(obj, key, value)
      self.plan.far_radar.ceiling = .05
      self.assertEqual(self.apply(self.plan, sm, self.carrot, False, None, .5), .5)
      self.assertIsNone(self.plan.far_radar.ceiling)
      setattr(obj, key, original)
    for reset, cutin in ((True, None), (False, -.5)):
      self.plan.far_radar.ceiling = .05
      self.assertEqual(self.apply(self.plan, sm, self.carrot, reset, cutin, .5), .5)
      self.assertIsNone(self.plan.far_radar.ceiling)
