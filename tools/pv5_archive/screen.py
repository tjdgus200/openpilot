"""Token-free PC review selection. Heuristics, never vehicle control limits."""

import math

POLICY = 'risk-first-v1'


def finite(value):
  return type(value) in (int, float) and math.isfinite(value)


def counts(rows, field):
  values = [row.get(field) for row in rows]
  return {'on': sum(value is True for value in values),
          'off': sum(value is False for value in values)}


def braking_context(rows):
  spread = [row for row in rows if finite(row.get('wheel_spread_kph'))]
  peak = max(spread, key=lambda row: row['wheel_spread_kph'], default=None)
  pose = [row['device_accel_x'] for row in rows if finite(row.get('device_accel_x'))]
  requests = [row['requested_accel'] for row in rows
              if row.get('long_active') is True and finite(row.get('requested_accel'))]
  context = {
    'samples': len(rows),
    'min_a': min(row['a'] for row in rows),
    'driver_brake': counts(rows, 'brake_pressed'),
    'driver_gas': counts(rows, 'gas_pressed'),
    'long_active': counts(rows, 'long_active'),
    'wheel_spread_samples': len(spread),
    'wheel_spread_gt_20_kph_samples': sum(row['wheel_spread_kph'] > 20 for row in spread),
    'device_accel_x_samples': len(pose),
  }
  if peak:
    context['peak_wheel_spread_kph'] = peak['wheel_spread_kph']
    context['peak_wheel_spread_t'] = round(peak['t'] - peak['wheel_spread_age_s'], 3)
  if pose:
    context['min_device_accel_x'] = min(pose)
  if requests:
    context['min_active_long_requested_accel'] = round(min(requests), 3)
  return context


def approach_context(rows):
  radar_runs, last_start = 0, None
  for row in rows:
    age, held = row.get('lead_age_s'), row.get('lead_radar_same_id_s')
    if not finite(age) or not finite(held):
      last_start = None
      continue
    start = row['t'] - age - held
    if last_start is None or abs(start - last_start) > 0.003:
      radar_runs += 1
      last_start = start
  return {
    'samples': len(rows),
    'min_ttc_s': round(min(row['lead_distance'] / -row['lead_relative_speed'] for row in rows), 3),
    'driver_brake': counts(rows, 'brake_pressed'),
    'driver_gas': counts(rows, 'gas_pressed'),
    'long_active': counts(rows, 'long_active'),
    'radar_observations': counts(rows, 'lead_radar'),
    'continuous_radar_track_runs': radar_runs,
    'max_continuous_radar_id_s': max((row['lead_radar_same_id_s'] for row in rows
                                     if finite(row.get('lead_radar_same_id_s'))), default=None),
  }


def select_review(result):
  rows = result.get('samples', [])
  hits, observations = {}, {}

  def observe(kind, row):
    observations.setdefault(kind, []).append(row)
    hit(kind, row['t'])

  def hit(kind, stamp):
    if finite(stamp) and stamp >= 0 and len(hits.setdefault(kind, [])) < 64:
      if not hits[kind] or stamp - hits[kind][-1] >= 0.5:
        hits[kind].append(stamp)

  previous = None
  for row in rows:
    stamp, speed, accel = (row.get(key) for key in ('t', 'v', 'a'))
    if not all(finite(value) for value in (stamp, speed, accel)):
      continue
    if speed >= 2:
      if accel <= -3:
        observe('hard_deceleration', row)
      # Ordinary small acceleration noise must not consume an AI review.
      if previous and 0.05 <= stamp - previous['t'] <= 0.3 and accel <= -1.5 and accel - previous['a'] <= -0.8:
        observe('abrupt_deceleration_onset', row)
      distance, relative = row.get('lead_distance'), row.get('lead_relative_speed')
      if finite(distance) and finite(relative) and distance > 0 and relative < -0.5:
        ttc = distance / -relative
        risk = ttc < 2 or (distance < 10 and relative <= -2)
        # Require two fresh observations for ordinary short TTC; under 1 s
        # is retained immediately. A target transition remains context, not
        # proof of radar failure or an obstacle in the driving corridor.
        if ttc < 1:
          observe('rapid_approach', row)
        elif risk and previous and 0.05 <= stamp - previous['t'] <= 0.3:
          old_d, old_v = previous.get('lead_distance'), previous.get('lead_relative_speed')
          if finite(old_d) and finite(old_v) and old_d > 0 and old_v < -0.5:
            if old_d / -old_v < 2 or (old_d < 10 and old_v <= -2):
              observe('rapid_approach', row)
    raw = row.get('scc_raw')
    if row.get('scc_metadata_fresh') is True and finite(raw) and raw <= -3:
      hit('stock_scc_hard_request', stamp)  # Requested acceleration, not measured braking.
    previous = row

  for marker in result.get('event_markers', []):
    if marker['kind'] in ('recorded_stock_aeb', 'recorded_system_disable', 'radar_value_jump', 'new_close_target'):
      hit(marker['kind'], marker['t'])
  for candidate in result.get('candidates', []):
    if candidate['kind'] in ('recorded_stock_aeb', 'recorded_system_disable', 'recorded_critical_alert', 'recorded_system_fault'):
      hit(candidate['kind'], candidate['first_seconds'])  # Retain first urgent event even if marker capacity was reached.
  # Retain normal cruise releases/assist operation as context only; they do
  # not open an AI review by themselves.
  ordered = sorted((stamp, kind) for kind, stamps in hits.items() for stamp in stamps)
  fault_context = result.get('fault_context', {})
  active_fault_times = sorted({states['moving_control_active']['t'] for states in fault_context.values()
                               if 'moving_control_active' in states and states['moving_control_active']['t'] >= 0})
  other_fault_times = {ev['t'] for states in fault_context.values() for state, ev in states.items()
                       if state.startswith('moving_') and ev['t'] >= 0}
  ordered = sorted(set(ordered) | {(stamp, 'recorded_system_fault') for stamp in other_fault_times})
  duration = result.get('duration_seconds')
  end = duration if finite(duration) and duration > 0 else max((stamp for stamp, _ in ordered), default=0) + 5
  windows = []
  for stamp, kind in ordered:
    start, stop = max(0, stamp - 5), min(end, stamp + 5)
    if windows and start <= windows[-1]['end_seconds'] and stop - windows[-1]['start_seconds'] <= 20:
      windows[-1]['end_seconds'] = round(max(stop, windows[-1]['end_seconds']), 3)
      windows[-1]['reasons'] = sorted(set(windows[-1]['reasons']) | {kind})
    else:
      windows.append({'start_seconds': round(start, 3), 'end_seconds': round(stop, 3), 'reasons': [kind]})
  priority = {kind: index for index, kind in enumerate(('recorded_stock_aeb', 'stock_scc_hard_request', 'hard_deceleration',
               'recorded_critical_alert', 'recorded_system_disable', 'recorded_system_fault', 'rapid_approach',
               'radar_value_jump', 'new_close_target', 'abrupt_deceleration_onset'))}

  def window_priority(window):
    rank = min(priority.get(kind, 99) for kind in window['reasons'])
    if any(window['start_seconds'] <= stamp <= window['end_seconds'] for stamp in active_fault_times):
      rank = min(rank, priority['recorded_system_fault'] - 0.5)
    return rank

  capped = len(windows) > 8
  if capped:
    windows = sorted(sorted(windows, key=window_priority)[:8],
                     key=lambda row: row['start_seconds'])
  for window in windows:
    context = {}
    for kind, summarize in (('hard_deceleration', braking_context), ('abrupt_deceleration_onset', braking_context),
                            ('rapid_approach', approach_context)):
      if kind not in window['reasons']:
        continue
      matched = [row for row in observations.get(kind, ()) if window['start_seconds'] <= row['t'] <= window['end_seconds']]
      if matched:
        context[kind] = summarize(matched)
    if context:
      window['driving_context'] = context
  result['screening_policy'] = POLICY
  result['screening_uses_AI_tokens'] = False
  result['raw_threshold_candidate_counts'] = {row['kind']: row['count'] for row in result.get('candidates', [])}
  result['candidates'] = [{'kind': kind, 'first_seconds': round(stamps[0], 3), 'count': len(stamps)} for kind, stamps in sorted(hits.items()) if stamps]
  result['review_windows'] = windows
  result['review_window_limit_reached'] = capped
  if result.get('status') != 'analysis_failed':
    result['status'] = ('review_candidates' if result['candidates'] else 'no_threshold_candidate')
  result['visual_semantics_evaluated'] = False
  result['next_check'] = 'Review only selected +/-5 s road-video/data windows; missing context stays unknown. No automatic tuning or deployment.'
  return result
