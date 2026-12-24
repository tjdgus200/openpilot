from types import SimpleNamespace as NS

import pytest

from openpilot.cereal import car, log
from openpilot.selfdrive.controls.lib.queue_follow import QueueFollow


def sample(state, tick, **updates):
  cs = NS(vEgo=.7, aEgo=0., standstill=False, brakePressed=False, gasPressed=False, softHoldActive=0,
          brakeHoldActive=False, parkingBrake=False, canValid=True)
  lead = NS(status=True, radar=True, radarTrackId=3, dRel=6., vLead=.7, vRel=0., aLeadK=0.)
  args = {"enabled": True, "stopping": False, "stop_distance": 5.3}
  for k, value in updates.items():
    if k in args:
      args[k] = value
    elif hasattr(cs, k):
      setattr(cs, k, value)
    else:
      assert hasattr(lead, k)
      setattr(lead, k, value)
  return state.update(cs, lead, 1. + tick * .05, **args)


@pytest.mark.parametrize("change", [
  {"enabled": False}, {"stopping": True}, {"standstill": True}, {"gasPressed": True},
  {"brakePressed": True}, {"softHoldActive": 1}, {"brakeHoldActive": True}, {"parkingBrake": True},
  {"canValid": False}, {"status": False}, {"radar": False}, {"radarTrackId": 5}, {"dRel": 4.},
  {"vRel": -.5}, {"aLeadK": -.6}, {"vLead": 0.}, {"vEgo": 5.}, {"aEgo": -1.},
  {"stop_distance": 4.4}, {"vRel": float('nan')}, {"dRel": float('inf')},
])
def test_crawl_withdrawal(change):
  state = QueueFollow()
  for i in range(90):
    amount = sample(state, i)
  assert amount == .5
  assert sample(state, 90, **change) == 0.


def test_fast_approach_and_distinct_timestamps():
  state = QueueFollow()
  for i in range(80):
    assert sample(state, i, vEgo=5. if i < 42 else .7) == 0.
  for i in range(80, 85):
    sample(state, i)
  assert 0. < sample(state, 85) < .1
  assert sample(state, 85) == 0.
  assert sample(state, 86) == 0.


def test_opening_range_can_never_move_standstill_reference():
  state = QueueFollow()
  for i in range(80):
    assert sample(state, i, standstill=True, stopping=i < 60, vEgo=0., vLead=.6,
                  vRel=.6, aLeadK=.4, dRel=5.4 + .03*i) == 0.


@pytest.mark.parametrize('withdraw', ['stale', 'fault', 'cutin', 'second', 'stop', 'gap', 'response', 'aeb', 'inactive', 'red'])
def test_plan_gate_with_native_messages(withdraw):
  class Messages(dict):
    def all_checks(self, service_list):
      return all(self.valid[k] and self.alive[k] for k in service_list)

  sm = Messages(carState=car.CarState(gearShifter='drive', vEgo=.7, canValid=True),
                radarState=log.RadarState(), carControl=car.CarControl(longActive=True),
                selfdriveState=log.SelfdriveState(personality='aggressive'), modelV2=None, controlsState=None)
  sm.alive = sm.valid = {name: True for name in sm}
  radar = sm['radarState']
  lead = radar.leadOne
  lead.status, lead.radar, lead.radarTrackId = True, True, 12
  lead.dRel, lead.vLead = 6., .7
  carrot = NS(leadAccelResponse=5, lane_change_active=False, soft_hold_active=0, stop_dist=1000., v_cruise=12.,
              xState=NS(name='lead'), carrot_stay_stop=False, user_stop_distance=-1., prepare_control_active=False,
              start_decision=None, signal_observation_color=0, stop_distance=5.3)
  queue = QueueFollow()

  def step(tick, stale=False):
    now = 1. + tick * .05
    sm.recv_time = {name: now for name in sm}
    sm.logMonoTime = {name: round(now * 1e9) - 1_000_000 for name in sm}
    if stale:
      sm.logMonoTime['carState'] -= 130_000_000
    return queue.update_from_plan(sm, carrot, now, enabled=True, stopping=False)

  for i in range(90):
    result = step(i)
  assert result == .5
  if withdraw == 'fault':
    radar.radarErrors.radarFault = True
  elif withdraw == 'cutin':
    radar.leadCutInRisk.status = True
  elif withdraw == 'second':
    radar.leadTwo.status = True
  elif withdraw == 'stop':
    carrot.stop_dist = 5.
  elif withdraw == 'gap':
    sm['selfdriveState'].personality = 'standard'
  elif withdraw == 'response':
    carrot.leadAccelResponse = 4
  elif withdraw == 'aeb':
    sm['carState'].stockAeb = True
  elif withdraw == 'inactive':
    sm['carControl'].longActive = False
  elif withdraw == 'red':
    carrot.signal_observation_color = 1
  assert step(90, stale=withdraw == 'stale') == 0.
  assert queue.track == -1
