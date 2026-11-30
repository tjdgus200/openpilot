import unittest

from tools.pv5_archive.analyze import Triage
from tools.pv5_archive.schema import full_schema
from tools.pv5_archive.screen import select_review
from tools.pv5_archive.review import selected_samples


def result(rows, markers=(), candidates=()):
  return {'status': 'review_candidates', 'samples': rows, 'event_markers': list(markers),
          'candidates': list(candidates), 'duration_seconds': 400}


class ScreeningChecks(unittest.TestCase):
  def test_matched_driving_evidence_reports_pedals_wheel_spread_and_radar_continuity(self):
    triage = Triage()
    with full_schema() as schema:
      def emit(topic, milliseconds, **fields):
        msg = schema.Event.new_message(valid=True, logMonoTime=100000000000 + milliseconds * 1000000)
        data = msg.init(topic)
        for name, value in fields.items():
          setattr(data, name, value)
        with schema.Event.from_bytes(msg.to_bytes()) as parsed:
          triage.accept(parsed)

      emit('carState', 0, canValid=True, vEgo=5, gearShifter='drive')
      emit('carControl', 10, longActive=False)
      emit('carState', 30, canValid=True, vEgo=5, gearShifter='drive',
           wheelSpeeds={'fl': 13, 'fr': 3, 'rl': 3, 'rr': 3})
      emit('carControl', 130, longActive=True, actuators={'accel': -2.5})
      emit('livePose', 80, sensorsOK=True, accelerationDevice={'x': 1.2, 'valid': True})
      emit('radarState', 90, leadOne={'status': True, 'radar': True, 'radarTrackId': 12341, 'dRel': 3, 'vRel': -4})
      emit('carState', 100, canValid=True, vEgo=5, aEgo=-5, gasPressed=True, gearShifter='drive')
      emit('radarState', 170, leadOne={'status': True, 'radar': True, 'radarTrackId': 12341, 'dRel': 3, 'vRel': -4})
      emit('carState', 200, canValid=True, vEgo=5, aEgo=-4, brakePressed=True, gearShifter='drive')
      emit('radarState', 280, leadOne={'status': True, 'radar': True, 'radarTrackId': 12342, 'dRel': 3, 'vRel': -4})
      emit('carState', 300, canValid=True, vEgo=5, aEgo=-4, gearShifter='drive')

    value = select_review(triage.result())
    report = selected_samples(value, 0)
    raw = report['samples']
    self.assertEqual([row.get('long_active') for row in raw], [None, False, True, None])
    self.assertEqual([row.get('lead_radar_same_id_s') for row in raw], [None, 0, 0.08, 0])
    self.assertNotIn('12341', str(report))
    self.assertNotIn('12342', str(report))
    context = report['selected_window']['driving_context']
    brakes = context['hard_deceleration']
    self.assertEqual(brakes['peak_wheel_spread_kph'], 36)
    self.assertEqual(brakes['peak_wheel_spread_t'], 0.03)
    self.assertEqual(brakes['min_device_accel_x'], 1.2)
    self.assertEqual(brakes['min_active_long_requested_accel'], -2.5)
    self.assertEqual(brakes['driver_brake'], {'on': 1, 'off': 2})
    approach = context['rapid_approach']
    self.assertEqual(approach['driver_gas'], {'on': 1, 'off': 2})
    self.assertEqual(approach['long_active'], {'on': 1, 'off': 1})
    self.assertEqual(approach['continuous_radar_track_runs'], 2)
    self.assertEqual(approach['max_continuous_radar_id_s'], 0.08)

  def test_fault_context_uses_event_time_and_keeps_missing_input_distinct(self):
    triage = Triage()
    with full_schema() as schema:
      def emit(topic, offset, *, valid=True, **fields):
        msg = schema.Event.new_message(valid=valid, logMonoTime=100000000000 + offset * 1000000)
        if topic == 'onroadEvents':
          msg.init(topic, 1)[0].name = 'commIssue'
        else:
          data = msg.init(topic)
          for k, v in fields.items():
            setattr(data, k, v)
        with schema.Event.from_bytes(msg.to_bytes()) as parsed:
          triage.accept(parsed)

      emit('carState', 0, canValid=True, vEgo=0)
      emit('onroadEvents', 10)
      emit('carState', 10000, canValid=True, vEgo=6)
      emit('carControl', 10010, latActive=True)
      emit('onroadEvents', 10020)
      emit('carControl', 10030, valid=False)
      emit('onroadEvents', 10040)
      emit('onroadEvents', 10200)
      emit('carState', 10300, canValid=False, vEgo=20)
      emit('onroadEvents', 10310)

    value = select_review(triage.result())
    contexts = value['fault_context']['commIssue']
    self.assertEqual({name: ev['count'] for name, ev in contexts.items()}, {
      'below_2_mps': 1, 'moving_control_active': 1, 'moving_control_unknown': 1, 'motion_unknown': 2,
    })
    self.assertEqual(contexts['moving_control_active'],
                     {'count': 1, 't': 10.02, 'v': 6, 'lat_active': True, 'long_active': False})
    self.assertIsNone(contexts['moving_control_unknown']['lat_active'])
    self.assertEqual(set(selected_samples(value, 0)['fault_context']['commIssue']), {'below_2_mps'})
    self.assertEqual(len(value['error_codes']), 1)

  def test_fault_during_active_control_gets_a_window_without_displacing_critical_alert(self):
    value = result([], markers=[{'kind': 'recorded_stock_aeb', 't': 390}], candidates=[
      {'kind': 'recorded_system_fault', 'first_seconds': 0, 'count': 20},
    ])
    value['fault_context'] = {
      'commIssue': {'moving_control_active': {'t': 380}},
      **{f'fault_{i}': {'moving_control_inactive': {'t': 30 * i}} for i in range(1, 11)},
    }
    result_with_context = select_review(value)
    windows = result_with_context['review_windows']
    self.assertEqual(len(windows), 8)
    self.assertTrue(any(w['start_seconds'] <= 380 <= w['end_seconds'] for w in windows))
    self.assertTrue(any('recorded_stock_aeb' in w['reasons'] for w in windows))

  def test_normal_noise_cruise_release_and_mild_scc_are_quiet(self):
    rows = [{'t': index / 10, 'v': 8, 'a': -0.5 if index % 2 else 0,
             'scc_active': True, 'scc_raw': -1, 'scc_metadata_fresh': True} for index in range(30)]
    value = select_review(result(rows, candidates=[{'kind': 'negative_jerk', 'count': 18}, {'kind': 'cruise_release', 'count': 1}]))
    self.assertEqual(value['candidates'], [])
    self.assertEqual(value['review_windows'], [])
    self.assertEqual(value['raw_threshold_candidate_counts']['negative_jerk'], 18)
    self.assertFalse(value['screening_uses_AI_tokens'])

  def test_strong_scc_request_requires_fresh_qualified_metadata(self):
    for fresh in (False, True):
      rows = [{'t': 20, 'v': 15, 'a': 0, 'scc_raw': -5, 'scc_metadata_fresh': fresh}]
      value = select_review(result(rows))
      self.assertEqual([row['kind'] for row in value['candidates']], ['stock_scc_hard_request'] if fresh else [])
      if fresh:
        self.assertEqual(value['review_windows'][0]['start_seconds'], 15)
        self.assertEqual(value['review_windows'][0]['end_seconds'], 25)
        self.assertEqual(rows[0]['a'], 0)  # Request is not measured deceleration.

  def test_short_ttc_needs_continuity_and_parked_close_object_is_quiet(self):
    row = {'t': 0, 'v': 15, 'a': 0, 'lead_distance': 8, 'lead_relative_speed': -5}
    self.assertFalse(select_review(result([row]))['candidates'])
    self.assertTrue(select_review(result([row, dict(row, t=0.1)]))['candidates'])
    self.assertTrue(select_review(result([dict(row, lead_distance=4)]))['candidates'])
    self.assertFalse(select_review(result([dict(row, v=0, lead_distance=1)]))['candidates'])

  def test_hard_braking_and_credible_abrupt_onset_are_retained(self):
    rows = [{'t': 0, 'v': 15, 'a': 0}, {'t': 0.1, 'v': 15, 'a': -1.6}, {'t': 0.2, 'v': 15, 'a': -3.2}]
    value = select_review(result(rows))
    self.assertEqual({row['kind'] for row in value['candidates']}, {'hard_deceleration', 'abrupt_deceleration_onset'})
    self.assertEqual(len(value['review_windows']), 1)

  def test_radar_jump_and_target_transition_are_distinguished_with_full_schema(self):
    with full_schema() as schema:
      for changed_id, expected in ((7, 'radar_value_jump'), (8, 'new_close_target')):
        triage = Triage()
        for index, (distance, identity) in enumerate(((50, 7), (20, changed_id))):
          event = schema.Event.new_message(logMonoTime=100000000000 + index * 50000000, valid=True)
          lead = event.init('radarState').leadOne
          lead.status, lead.radar, lead.radarTrackId, lead.dRel, lead.vRel = True, True, identity, distance, -2.0
          with schema.Event.from_bytes(event.to_bytes()) as parsed:
            triage.accept(parsed)
        value = select_review(triage.result())
        self.assertEqual({row['kind'] for row in value['candidates']}, {expected})

  def test_aeb_and_disable_are_kept_and_windows_are_bounded(self):
    markers = [{'kind': 'recorded_stock_aeb', 't': index * 40} for index in range(10)]
    markers.append({'kind': 'recorded_system_disable', 't': 0})
    value = select_review(result([], markers=markers))
    self.assertEqual(len(value['review_windows']), 8)
    self.assertTrue(value['review_window_limit_reached'])
    self.assertTrue(all(0 <= row['end_seconds'] - row['start_seconds'] <= 20 for row in value['review_windows']))

  def test_late_emergency_has_priority_over_many_earlier_low_priority_windows(self):
    markers = [{'kind': 'radar_value_jump', 't': index * 30} for index in range(10)]
    markers.append({'kind': 'recorded_stock_aeb', 't': 380})
    value = select_review(result([], markers=markers))
    self.assertTrue(any('recorded_stock_aeb' in row['reasons'] for row in value['review_windows']))
    self.assertEqual(len(value['review_windows']), 8)

  def test_reviewer_only_receives_selected_window_and_alignment_is_not_invented(self):
    rows = [{'t': index, 'v': 20, 'a': 0} for index in range(60)]
    value = select_review(result(rows, markers=[{'kind': 'recorded_stock_aeb', 't': 30}]))
    review = selected_samples(value, 0)
    self.assertEqual([row['t'] for row in review['samples']], list(range(25, 36)))
    self.assertFalse(review['video_time_alignment_verified'])
    with self.assertRaises(ValueError):
      selected_samples(value, 8)

