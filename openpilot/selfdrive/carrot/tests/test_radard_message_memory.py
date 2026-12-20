"""Exercise the production publisher with real Cap'n Proto arenas, without IPC."""
import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

from openpilot.cereal import car, log
from openpilot.selfdrive.carrot.radar.pv5_cutin_candidates import pv5_cutin_candidates


LIST_FIELDS = {
  'leadsLeft': 'leads_left', 'leadsCenter': 'leads_center',
  'leadsRight': 'leads_right', 'leadsCutIn': 'leads_cutin',
  'leadsLeft2': 'leads_left2', 'leadsRight2': 'leads_right2',
}
LEAD_FIELDS = {
  'leadOne': 'lead_one', 'leadTwo': 'lead_two', 'leadLeft': 'lead_left',
  'leadRight': 'lead_right', 'leadCutInRisk': 'lead_cutin_risk',
}


def load_publisher(source=None):
  # Load the actual methods while excluding device-only Params/IPC imports.
  # The controller output is supplied below; serialization is never mocked.
  path = Path(__file__).parents[1] / 'radar/radard_dpath.py'
  tree = ast.parse(path.read_text(encoding='utf8') if source is None else source)
  names = {'DPathRadarD', 'empty_lead', '_yaw_rate', '_model_measurement_time_s'}
  body = [ast.ImportFrom(module='__future__', names=[ast.alias(name='annotations')], level=0)]
  body += [node for node in tree.body if (
    isinstance(node, (ast.ClassDef, ast.FunctionDef)) and node.name in names
  ) or (isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == 'EMPTY_LEAD' for t in node.targets))]

  def new_message(service):
    event = log.Event.new_message()
    event.init(service)
    return event

  namespace = {'log': log, 'messaging': SimpleNamespace(new_message=new_message),
               'pv5_cutin_candidates': pv5_cutin_candidates}
  exec(compile(ast.fix_missing_locations(ast.Module(body=body, type_ignores=[])), str(path), 'exec'), namespace)
  return namespace['DPathRadarD'], namespace['empty_lead']


class Inputs(dict):
  def __init__(self):
    super().__init__(modelV2=SimpleNamespace(timestampEof=1_000_000_000),
                     carState=SimpleNamespace(vEgo=10.0), livePose=SimpleNamespace())
    self.logMonoTime = {'modelV2': 1_050_000_000, 'liveTracks': 1_000_000_000, 'carState': 1_000_000_000}
    self.valid = True

  def all_checks(self):
    return self.valid


def publisher_fixture(source=None):
  cls, empty_lead = load_publisher(source)
  radar = cls.__new__(cls)
  output = SimpleNamespace(**{field: [] for field in LIST_FIELDS.values()},
                           **{field: None for field in LEAD_FIELDS.values()})
  radar.controller = SimpleNamespace(update=lambda **kwargs: output)
  radar.is_pv5 = False
  radar.candidate_clock = None
  radar.radar_state = log.RadarState.new_message()
  radar.radar_state_valid = False
  return radar, output, Inputs(), car.RadarData.new_message(), empty_lead


@pytest.mark.parametrize('count', (0, 1, 16))
def test_repeated_publication_has_bounded_arena(count):
  radar, output, sm, rr, empty_lead = publisher_fixture()
  lead = dict(empty_lead(), status=True, dRel=23.0, radarTrackId=17)
  for field in LIST_FIELDS.values():
    setattr(output, field, [lead] * count)
  for field in LEAD_FIELDS.values():
    setattr(output, field, lead)
  # Check total allocated segments, not total_size: the latter visits only
  # reachable objects and misses allocations orphaned by list replacement.
  radar.update(sm, rr)
  baseline = sum(map(len, radar.radar_state.to_segments()))
  pm = SimpleNamespace(send=lambda service, message: message.to_bytes())
  for _ in range(2000):
    radar.update(sm, rr)
    radar.publish(pm)
  assert sum(map(len, radar.radar_state.to_segments())) == baseline


def test_publication_replaces_lists_leads_errors_and_validity():
  radar, output, sm, rr, empty_lead = publisher_fixture()
  published = []
  pm = SimpleNamespace(send=lambda service, message: published.append(message.to_bytes()))
  for frame, count in enumerate((3, 0, 1, 5, 0)):
    sm.valid = frame % 2 == 0
    sm.logMonoTime['modelV2'] += 50_000_000
    rr.errors.canError = bool(count)
    lead = dict(empty_lead(), status=True, dRel=float(frame + 10), radarTrackId=frame)
    for field in LIST_FIELDS.values():
      setattr(output, field, [lead] * count)
    for field in LEAD_FIELDS.values():
      setattr(output, field, lead if count else None)
    radar.update(sm, rr)
    radar.publish(pm)
    with log.Event.from_bytes(published[-1]) as event:
      assert event.valid == sm.valid
      assert event.radarState.mdMonoTime == sm.logMonoTime['modelV2']
      assert event.radarState.carStateMonoTime == sm.logMonoTime['carState']
      assert event.radarState.radarErrors.to_dict() == rr.errors.to_dict()
      for field in LIST_FIELDS:
        assert len(getattr(event.radarState, field)) == count
        assert all(item.dRel == lead['dRel'] for item in getattr(event.radarState, field))
      for field in LEAD_FIELDS:
        assert getattr(event.radarState, field).to_dict() == (lead if count else empty_lead())
  with log.Event.from_bytes(published[0]) as first:
    assert first.radarState.leadOne.dRel == 10.0
    assert len(first.radarState.leadsLeft) == 3


def test_pv5_scan_time_and_hazards_are_forwarded_together():
  radar, output, sm, rr, _ = publisher_fixture()
  output.pv5_lane_radar_blocked = (True, False)
  output.pv5_lane_radar_occupied = (True, True)
  stamp = rr.pv5FrontScanMonoTime = sm["modelV2"].timestampEof
  for age in (0, 50_000_000, 150_000_000, 150_000_001):
    sm["modelV2"].timestampEof = stamp + age
    sm.logMonoTime['modelV2'] = stamp + age + 10_000_000
    radar.update(sm, rr)
    current = age <= 150_000_000
    assert radar.radar_state.pv5FrontScanMonoTime == (stamp if current else 0)
    assert radar.radar_state.pv5LeftLaneRadarBlocked == current
    assert not radar.radar_state.pv5RightLaneRadarBlocked
    assert radar.radar_state.pv5LeftLaneRadarOccupied == current
    assert radar.radar_state.pv5RightLaneRadarOccupied == current
  sm["modelV2"].timestampEof = stamp
  rr.errors.wrongConfig = True
  radar.update(sm, rr)
  assert radar.radar_state.pv5FrontScanMonoTime == 0
  rr.errors.wrongConfig = False
  output.pv5_lane_radar_blocked = None
  radar.update(sm, rr)
  assert radar.radar_state.pv5FrontScanMonoTime == 0


def _front_point(track_id, stamp, **updates):
  return dict(dict(trackId=track_id, measured=True, radarSource='frontRadar', dRel=20., yRel=1.5, vRel=-4.,
                   pv5InMyLane=2, pv5InMyLaneMonoTime=stamp, pv5Substate=255, pv5MissCount=255,
                   pv5RelatedSlot=255, pv5RelatedTrackId=0, trackState=0), **updates)


def _candidate_fixture():
  radar, output, sm, rr, empty_lead = publisher_fixture()
  radar.is_pv5 = True
  sm['carState'] = car.CarState.new_message(vEgo=10., canValid=True)
  output.pv5_lane_radar_blocked = None
  output.pv5_lane_radar_occupied = None
  stamp = sm.logMonoTime['liveTracks']
  target = sm['carState'].pv5CollisionWarning
  target.version, target.sourceValid, target.targetValid = 1, True, True
  target.sourceMonoTime, target.distance, target.relativeSpeed = stamp, 20., -4.
  rr.pv5FrontScanMonoTime = stamp
  output.lead_one = dict(empty_lead(), status=True, radar=True, radarTrackId=32)
  output.lead_two = dict(empty_lead(), status=True, radar=True, radarTrackId=33)
  output.leads_cutin = [output.lead_two]
  return radar, output, sm, rr, stamp


def test_pv5_candidate_roundtrip_preserves_existing_radar_outputs():
  radar, _, sm, rr, stamp = _candidate_fixture()
  rr.points = [_front_point(32, stamp), _front_point(33, stamp, dRel=25.)]
  radar.is_pv5 = False
  radar.update(sm, rr)
  baseline = radar.radar_state.to_dict()
  radar.is_pv5 = True
  radar.update(sm, rr)
  messages = []
  radar.publish(SimpleNamespace(send=lambda service, message: messages.append(message.to_bytes())))
  with log.Event.from_bytes(messages[0]) as event:
    values = event.radarState.to_dict()
    result = values.pop('pv5CutInCandidates')
    assert values == baseline
    assert result == [
      dict(radarTrackId=32, sourceMonoTime=stamp, dRel=20., yRel=1.5, vRel=-4., matchesLeadOne=True,
           matchesLeadTwo=False, matchesSccTarget=True, matchesExistingCutIn=False, evidenceClass='unknown',
           inMyLaneSubstate=255, inMyLaneMissCount=255, relatedSlot=255, relatedTrackId=0,
           possibleLinkedDuplicate=False),
      dict(radarTrackId=33, sourceMonoTime=stamp, dRel=25., yRel=1.5, vRel=-4., matchesLeadOne=False,
           matchesLeadTwo=True, matchesSccTarget=False, matchesExistingCutIn=True, evidenceClass='unknown',
           inMyLaneSubstate=255, inMyLaneMissCount=255, relatedSlot=255, relatedTrackId=0,
           possibleLinkedDuplicate=False),
    ]


def test_pv5_linked_duplicate_is_only_a_same_scan_geometry_hypothesis():
  radar, _, sm, rr, stamp = _candidate_fixture()
  rr.pv5FrontScanMonoTime = stamp - 10_000_000
  rr.points = [
    _front_point(32, stamp, dRel=20., yRel=1.0, vRel=-2., pv5Substate=3, pv5MissCount=0,
                 pv5RelatedSlot=2, pv5RelatedTrackId=33, trackState=2),
    _front_point(33, stamp - 10_000_000, dRel=12., yRel=1.5, vRel=-2.5,
                 pv5Substate=4, pv5MissCount=1, trackState=3),
  ]
  radar.update(sm, rr)
  candidates = radar.radar_state.pv5CutInCandidates
  assert [candidate.radarTrackId for candidate in candidates] == [32, 33]
  assert candidates[0].evidenceClass == 'measured'
  assert candidates[1].evidenceClass == 'estimated'
  assert candidates[0].possibleLinkedDuplicate
  # Still within the nomination window, but before the start of the current scan.
  rr.points[1].pv5InMyLaneMonoTime = stamp - 20_000_000
  radar.update(sm, rr)
  assert [candidate.radarTrackId for candidate in radar.radar_state.pv5CutInCandidates] == [32, 33]
  assert not radar.radar_state.pv5CutInCandidates[0].possibleLinkedDuplicate


def test_pv5_evidence_class_requires_consistent_state_substate_and_misses():
  radar, _, sm, rr, stamp = _candidate_fixture()
  rr.points = [
    _front_point(32, stamp, pv5Substate=3, pv5MissCount=0, trackState=2),
    _front_point(33, stamp, pv5Substate=4, pv5MissCount=1, trackState=3),
    _front_point(34, stamp, pv5Substate=4, pv5MissCount=1, trackState=2),
    _front_point(35, stamp, pv5Substate=3, pv5MissCount=0, trackState=3),
    _front_point(36, stamp, pv5Substate=3, pv5MissCount=1, trackState=2),
    _front_point(37, stamp, pv5Substate=4, pv5MissCount=0, trackState=3),
    _front_point(38, stamp, pv5Substate=3, pv5MissCount=0, trackState=1),
    _front_point(39, stamp, pv5Substate=4, pv5MissCount=16, trackState=3),
  ]
  radar.update(sm, rr)
  candidates = radar.radar_state.pv5CutInCandidates
  assert [candidate.radarTrackId for candidate in candidates] == list(range(32, 40))
  assert [candidate.evidenceClass for candidate in candidates] == [
    'measured', 'estimated', 'unknown', 'unknown', 'unknown', 'unknown', 'unknown', 'unknown',
  ]


def test_pv5_linked_duplicate_requires_scan_anchor_and_in_range_relation():
  radar, _, sm, rr, stamp = _candidate_fixture()
  rr.points = [
    _front_point(32, stamp, dRel=20., yRel=1., vRel=-2., pv5RelatedSlot=33, pv5RelatedTrackId=64),
    _front_point(33, stamp - 10_000_000, dRel=12., yRel=1.5, vRel=-2.5),
  ]
  rr.pv5FrontScanMonoTime = 0
  radar.update(sm, rr)
  candidates = radar.radar_state.pv5CutInCandidates
  assert [candidate.radarTrackId for candidate in candidates] == [32, 33]
  assert not candidates[0].possibleLinkedDuplicate

  rr.pv5FrontScanMonoTime = stamp - 10_000_000
  radar.update(sm, rr)
  candidates = radar.radar_state.pv5CutInCandidates
  assert [candidate.radarTrackId for candidate in candidates] == [32, 33]
  assert not candidates[0].possibleLinkedDuplicate


def test_pv5_nomination_rejects_old_missing_future_wrong_type_and_invalid_radar_samples():
  radar, _, sm, rr, stamp = _candidate_fixture()
  rr.points = [
    _front_point(32, stamp - 50_000_000, dRel=.8),
    _front_point(33, stamp, dRel=60.),
    _front_point(34, stamp - 50_000_001),
    _front_point(35, stamp + 1),
    _front_point(36, 0),
    _front_point(37, stamp, measured=False),
    _front_point(38, stamp, radarSource='scc'),
    _front_point(39, stamp, pv5InMyLane=1),
    _front_point(40, stamp, dRel=60.001),
    _front_point(41, stamp, dRel=.799),
    _front_point(42, stamp, yRel=float('nan')),
    _front_point(64, stamp),
  ]
  radar.update(sm, rr)
  assert [item.radarTrackId for item in radar.radar_state.pv5CutInCandidates] == [32, 33]
  sm.valid = False
  radar.update(sm, rr)
  assert not radar.radar_state.pv5CutInCandidates
  sm.valid = True
  rr.errors.radarFault = True
  radar.update(sm, rr)
  assert not radar.radar_state.pv5CutInCandidates


def test_pv5_scc_match_checks_unflagged_rivals_and_source_freshness():
  radar, _, sm, rr, stamp = _candidate_fixture()
  for age_offset in (0, 25_000_000, 25_000_001, 50_000_000, 50_000_001):
    rr.points = [_front_point(32, stamp), _front_point(33, stamp - age_offset, dRel=21., pv5InMyLane=0)]
    radar.update(sm, rr)
    assert radar.radar_state.pv5CutInCandidates[0].matchesSccTarget == (age_offset > 50_000_000)

  target = sm['carState'].pv5CollisionWarning
  for version, source_valid, target_valid, scc_stamp in (
    (0, True, True, stamp), (2, True, True, stamp),
    (1, False, True, stamp), (1, True, False, stamp),
    (1, True, True, 0), (1, True, True, stamp + 1), (1, True, True, stamp - 25_000_001),
  ):
    target.version, target.sourceValid, target.targetValid = version, source_valid, target_valid
    target.sourceMonoTime = scc_stamp
    radar.update(sm, rr)
    assert not radar.radar_state.pv5CutInCandidates[0].matchesSccTarget

  target.sourceMonoTime = stamp - 25_000_000
  for age_offset in (25_000_000, 25_000_001, 50_000_000):
    rr.points = [_front_point(32, stamp - age_offset)]
    radar.update(sm, rr)
    assert radar.radar_state.pv5CutInCandidates[0].matchesSccTarget == (age_offset <= 25_000_000)


def test_pv5_uses_decision_clock_to_reject_queued_old_samples_and_future_publishers():
  radar, _, sm, rr, stamp = _candidate_fixture()
  rr.points = [_front_point(32, stamp)]
  radar.candidate_clock = lambda: stamp + 100_000_000
  radar.update(sm, rr)
  assert radar.radar_state.pv5CutInCandidates
  radar.candidate_clock = lambda: stamp + 100_000_001
  radar.update(sm, rr)
  assert not radar.radar_state.pv5CutInCandidates
  assert radar.radar_state_valid
  radar.candidate_clock = lambda: stamp + 100_000_000
  sm.logMonoTime['modelV2'] = stamp + 100_000_001
  radar.update(sm, rr)
  assert not radar.radar_state.pv5CutInCandidates
