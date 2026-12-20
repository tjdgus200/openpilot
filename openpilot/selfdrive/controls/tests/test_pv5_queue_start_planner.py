import ast
from pathlib import Path
from types import SimpleNamespace as NS
import time
import unittest
from unittest.mock import Mock


class TestQueueStartPlanner(unittest.TestCase):
  @classmethod
  def setUpClass(cls):
    source = Path(__file__).parents[1] / 'lib' / 'longitudinal_planner.py'
    tree = ast.parse(source.read_text(encoding='utf-8'), filename=str(source))
    planner = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == 'LongitudinalPlanner')
    publish = next(node for node in planner.body if isinstance(node, ast.FunctionDef) and node.name == 'publish')
    cls.publish_code = compile(ast.Module(body=[publish], type_ignores=[]), str(source), 'exec')

  def publish(self, mode=5, *, track=37, experimental=False, valid=True, radar_valid=True,
              radar_alive=True, mpc_mode='acc', solve_ok=True, crash_cnt=0):
    # Exercise the production publisher without the native MPC dependency.
    plan = NS(deprecated=NS(), modelPlusReady=False, modelPlusGoTrack=-1,
              modelPlusFarLimit=-1., modelPlusGapLimit=-1.)
    msg = NS(logMonoTime=20, longitudinalPlan=plan)
    namespace = {'messaging': NS(new_message=Mock(return_value=msg)), 'time': time}
    exec(self.publish_code, namespace)

    sm = Mock()
    sm.all_checks.return_value = valid
    sm.valid = {'radarState': radar_valid}
    sm.alive = {'radarState': radar_alive}
    sm.logMonoTime = {'modelV2': 10, 'radarState': 15}
    inputs = {'carState': NS(vEgo=0.), 'selfdriveState': NS(experimentalMode=experimental),
              'radarState': NS(leadOne=NS(status=True))}
    sm = _PlannerInputs(sm, inputs)
    trajectory = Mock()
    trajectory.tolist.return_value = []
    planner = NS(
      control_mode=mode, departed_track=track, lead_fusion=None,
      far_radar=NS(previous=None, ceiling=0.4), gap_follower=Mock(), stationary_lead=Mock(),
      mpc=NS(mode=mpc_mode, last_solve_ok=solve_ok, crash_cnt=crash_cnt, solve_time=0.,
             source='lead0', a_change_cost=0., t_follow=1.45, desired_distance=6.),
      v_desired_trajectory=trajectory, a_desired_trajectory=trajectory, j_desired_trajectory=trajectory,
      fcw=False, output_a_target=0.1, output_a_target_base=0.1, lead_preview=0.,
      lead_preview_action_time=0., lead_preview_accel=0., output_v_target_now=0.2, output_j_target_now=0.,
      output_should_stop=False, allow_throttle=True, v_cruise_kph=30.,
      coasting_target=0., coasting_percent=0, reset_decel_timer=False,
    )
    carrot = NS(trafficStopModelLeadOffset=0., xState=NS(value=0), trafficState=NS(value=0),
                signal_detection_suspended=False, signal_observation_color=0, start_decision=None,
                prepare_control_active=False, signal_green_active=False, events=Mock(), myDrivingMode=NS(value=0))
    pm = Mock()
    namespace['publish'](planner, sm, pm, carrot)
    pm.send.assert_called_once_with('longitudinalPlan', msg)
    return plan, planner

  def test_mode5_uses_only_queue_evidence(self):
    for track in (-1, 37):
      with self.subTest(track=track):
        plan, planner = self.publish(track=track)
        self.assertEqual((plan.longitudinalControlMode, plan.modelPlusReady, plan.modelPlusGoTrack),
                         (5, True, track))
        self.assertEqual((plan.modelPlusFarLimit, plan.modelPlusGapLimit), (-1., -1.))
        planner.gap_follower.publish.assert_not_called()
        planner.stationary_lead.publish.assert_not_called()

  def test_mode5_does_not_publish_unusable_evidence(self):
    for params in ({'experimental': True}, {'mpc_mode': 'blended'}, {'valid': False},
                   {'radar_valid': False}, {'radar_alive': False}, {'solve_ok': False}, {'crash_cnt': 1}):
      with self.subTest(**params):
        plan, _ = self.publish(**params)
        self.assertEqual((plan.modelPlusReady, plan.modelPlusGoTrack), (False, -1))

  def test_mode4_preserves_published_signals(self):
    plan, planner = self.publish(mode=4)
    self.assertEqual((plan.modelPlusReady, plan.modelPlusGoTrack, plan.modelPlusFarLimit), (True, 37, 0.4))
    planner.gap_follower.publish.assert_called_once()
    planner.stationary_lead.publish.assert_called_once()
    # These mode-4 fields retain their original, independent admission rules.
    plan, _ = self.publish(mode=4, crash_cnt=1, valid=False)
    self.assertEqual((plan.modelPlusReady, plan.modelPlusGoTrack), (True, 37))
    plan, _ = self.publish(mode=4, experimental=True)
    self.assertEqual((plan.modelPlusReady, plan.modelPlusGoTrack), (True, -1))

  def test_other_modes_omit_queue_signals(self):
    for mode in (1, 2, 3):
      with self.subTest(mode=mode):
        plan, _ = self.publish(mode=mode)
        self.assertEqual((plan.modelPlusReady, plan.modelPlusGoTrack), (False, -1))


class _PlannerInputs:
  def __init__(self, sm, inputs):
    self.sm = sm
    self.inputs = inputs

  def __getattr__(self, name):
    return getattr(self.sm, name)

  def __getitem__(self, name):
    return self.inputs[name]
