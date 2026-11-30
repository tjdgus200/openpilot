"""Read-only PV5 front-radar candidates for diagnostics and replay."""

from math import isfinite


NOMINATION_MAX_AGE_NS = 100_000_000
SCC_CORROBORATION_MAX_AGE_NS = 75_000_000
SCC_MAX_DISTANCE_DELTA_M = 1.4
SCC_MAX_SPEED_DELTA_MPS = 0.7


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


def pv5_cutin_candidates(points, car_state, car_ns, radar_ns, decision_ns, output):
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
               matchesSccTarget=p.trackId == scc_track_id, matchesExistingCutIn=p.trackId in existing_cutin_ids)
          for p in candidates]
