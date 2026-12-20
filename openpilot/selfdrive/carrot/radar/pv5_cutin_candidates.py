"""Read-only PV5 front-radar candidates for diagnostics and replay."""

from math import isfinite


NOMINATION_MAX_AGE_NS = 100_000_000
SCC_CORROBORATION_MAX_AGE_NS = 75_000_000
SCC_MAX_DISTANCE_DELTA_M = 1.4
SCC_MAX_SPEED_DELTA_MPS = 0.7
SAME_SCAN_MAX_DELTA_NS = 50_000_000


def _fresh_front_point(point, radar_ns, decision_ns):
  stamp = point.pv5InMyLaneMonoTime
  return (point.measured and point.radarSource == 'frontRadar' and 32 <= point.trackId <= 63
          and 0 < stamp <= radar_ns and 0 <= decision_ns - stamp <= NOMINATION_MAX_AGE_NS
          and isfinite(point.dRel) and isfinite(point.yRel) and isfinite(point.vRel) and point.dRel > 0.)


def _unique_scc_match(points, car_state, car_ns, radar_ns, decision_ns):
  if not (car_state.canValid and not car_state.canTimeout and 0 < car_ns <= decision_ns):
    return None
  scc = car_state.pv5CollisionWarning
  if (scc.version != 1 or not scc.sourceValid or not scc.targetValid
      or not 0 < scc.sourceMonoTime <= car_ns or decision_ns - scc.sourceMonoTime > SCC_CORROBORATION_MAX_AGE_NS
      or not (0. < scc.distance < 150.) or not isfinite(scc.relativeSpeed)):
    return None

  track_id = None
  for point in points:
    if not _fresh_front_point(point, radar_ns, decision_ns):
      continue
    dt_s = (scc.sourceMonoTime - point.pv5InMyLaneMonoTime) * 1e-9
    distance_at_scc = point.dRel + point.vRel * dt_s
    if (abs(distance_at_scc - scc.distance) <= SCC_MAX_DISTANCE_DELTA_M
        and abs(point.vRel - scc.relativeSpeed) <= SCC_MAX_SPEED_DELTA_MPS):
      # A 75–100 ms match can veto uniqueness, but cannot corroborate a target.
      if track_id is not None or decision_ns - point.pv5InMyLaneMonoTime > SCC_CORROBORATION_MAX_AGE_NS:
        return None
      track_id = point.trackId
  return track_id


def _radar_lead_id(lead):
  return lead['radarTrackId'] if lead and lead['status'] and lead['radar'] else None


def _evidence_class(point):
  substate = getattr(point, 'pv5Substate', 255)
  misses = getattr(point, 'pv5MissCount', 255)
  state = getattr(point, 'trackState', 0)
  if state == 2 and substate == 3 and misses == 0:
    return 'measured'
  if state == 3 and substate == 4 and 1 <= misses <= 15:
    return 'estimated'
  return 'unknown'


def _possible_linked_duplicate(point, points, radar_ns, decision_ns, front_scan_ns):
  related_id = getattr(point, 'pv5RelatedTrackId', 0)
  slot = getattr(point, 'pv5RelatedSlot', 255)
  if not 0 < front_scan_ns <= radar_ns or not 1 <= slot <= 32 or related_id != slot + 31 or related_id == point.trackId:
    return False
  point_scan_offset = point.pv5InMyLaneMonoTime - front_scan_ns
  if not 0 <= point_scan_offset < SAME_SCAN_MAX_DELTA_NS:
    return False
  for linked in points:
    if linked.trackId != related_id or not _fresh_front_point(linked, radar_ns, decision_ns):
      continue
    linked_scan_offset = linked.pv5InMyLaneMonoTime - front_scan_ns
    if not 0 <= linked_scan_offset < SAME_SCAN_MAX_DELTA_NS:
      continue
    closer_by = point.dRel - linked.dRel
    if (1.0 <= closer_by <= 16.0 and abs(point.yRel - linked.yRel) < 1.5
        and abs(point.vRel - linked.vRel) < 1.5):
      return True
  return False


def pv5_cutin_candidates(points, car_state, car_ns, radar_ns, decision_ns, output, front_scan_ns=0):
  candidates = None
  for point in points:
    if (point.pv5InMyLane == 2 and _fresh_front_point(point, radar_ns, decision_ns)
        and 0.8 <= point.dRel <= 60.):
      if candidates is None:
        candidates = []
      candidates.append(point)
  if candidates is None:
    return ()

  scc_track_id = _unique_scc_match(points, car_state, car_ns, radar_ns, decision_ns)
  lead_one_id = _radar_lead_id(output.lead_one)
  lead_two_id = _radar_lead_id(output.lead_two)
  existing_cutin_ids = {_radar_lead_id(lead) for lead in output.leads_cutin}
  return [dict(radarTrackId=p.trackId, sourceMonoTime=p.pv5InMyLaneMonoTime, dRel=p.dRel, yRel=p.yRel, vRel=p.vRel,
               matchesLeadOne=p.trackId == lead_one_id, matchesLeadTwo=p.trackId == lead_two_id,
               matchesSccTarget=p.trackId == scc_track_id, matchesExistingCutIn=p.trackId in existing_cutin_ids,
               evidenceClass=_evidence_class(p), inMyLaneSubstate=getattr(p, 'pv5Substate', 255),
               inMyLaneMissCount=getattr(p, 'pv5MissCount', 255), relatedSlot=getattr(p, 'pv5RelatedSlot', 255),
               relatedTrackId=getattr(p, 'pv5RelatedTrackId', 0),
               possibleLinkedDuplicate=_possible_linked_duplicate(p, points, radar_ns, decision_ns, front_scan_ns))
          for p in candidates]
