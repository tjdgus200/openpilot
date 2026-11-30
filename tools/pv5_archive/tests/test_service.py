import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from openpilot.system.pv5_incidents.archive_protocol import ZERO_CHAIN, advance, encode
from openpilot.system.pv5_incidents.priority import FAULT_ALERTS
from tools.pv5_archive.dispatch import ArchiveDispatch
from tools.pv5_archive.service import AnalysisQueue
from tools.pv5_archive.store import Store
from tools.pv5_archive.tests.test_store import KEY, description
from tools.pv5_archive.schema import full_schema


class ServiceChecks(unittest.TestCase):
  def setUp(self):
    self.temp = tempfile.TemporaryDirectory(prefix='pv5-analysis-events-')
    self.root = Path(self.temp.name)
    self.store = Store(self.root / 'private', KEY, reserve=0)

  def tearDown(self):
    self.temp.cleanup()

  def result(self, token, status='review_candidates', kind='recorded_stock_aeb'):
    self.store.analyzed(token, {'status': status, 'candidates': [{'kind': kind}] if kind else [], 'missing_services': []})

  def test_actual_bounded_pc_child_video_only_reports_insufficient_not_success(self):
    value = description({'fcamera.hevc': b'video_only'})
    self.store.begin(encode(value))
    entry = value['files'][0]
    self.store.chunk(entry['file_id'], 0, b'video_only')
    self.store.seal(entry['file_id'], encode({'size': entry['size'], 'chain': advance(ZERO_CHAIN, b'video_only')}))
    notify = []
    queue = AnalysisQueue(self.store, sys.executable, Path(__file__).resolve().parents[3], lambda: notify.append(True))
    self.assertTrue(queue.step())
    self.assertFalse(queue.step())
    self.assertEqual(notify, [True])
    with self.store.db() as db:
      value = json.loads(db.execute('SELECT summary FROM results').fetchone()[0])
    self.assertEqual(value['status'], 'insufficient_data')
    self.assertEqual(value['missing_services'], ['rlog'])

  def test_normal_upload_is_quiet_and_accepted_event_is_not_resent(self):
    sent = []
    dispatch = ArchiveDispatch(
      self.store,
      self.root / 'events',
      lambda: {'enabled': True, 'push_policy': 'analysis_only'},
      lambda path, _: sent.append(json.loads(path.read_bytes())) or {'status': 'accepted'},
      clock=lambda: 10000,
    )
    self.result('a' * 64, 'no_threshold_candidate', None)
    dispatch.step()
    self.assertEqual(sent, [])
    self.assertIsNone(dispatch.next_due)
    self.result('b' * 64)
    dispatch.step()
    dispatch.step()
    self.assertEqual(len(sent), 1)
    self.assertEqual(sent[0]['kind'], 'archive_analysis')
    self.assertIsNone(dispatch.next_due)

  def test_screened_normal_or_incomplete_without_risk_does_not_wake_AI(self):
    calls = []
    dispatch = ArchiveDispatch(self.store, self.root / 'events', lambda: {'enabled': True, 'push_policy': 'analysis_only'},
                              lambda *_: calls.append(True) or {'status': 'accepted'}, clock=lambda: 10000)
    self.store.analyzed('c' * 64, {'status': 'insufficient_data', 'candidates': [], 'missing_services': ['radarState'],
                                  'screening_policy': 'risk-first-v1'})
    dispatch.step()
    self.assertEqual(calls, [])
    self.assertIsNone(dispatch.next_due)

  def test_actual_bounded_child_full_schema_and_recorded_source_identity(self):
    import zstandard

    with full_schema() as schema:
      events = []
      init = schema.Event.new_message(valid=True, logMonoTime=1000000000)
      init.init('initData').gitCommit = 'd' * 40
      events.append(init.to_bytes())
      cp = schema.Event.new_message(valid=True, logMonoTime=100000000000)
      cp.init('carParams').carFingerprint = 'KIA_PV5'
      events.append(cp.to_bytes())
      for index in range(20):
        event = schema.Event.new_message(valid=True, logMonoTime=100000000000 + index * 50000000)
        cs = event.init('carState')
        cs.canValid, cs.vEgo, cs.aEgo = True, 15.0, -4.0
        events.append(event.to_bytes())
      data = zstandard.ZstdCompressor().compress(b''.join(events))
    value = description({'rlog.zst': data})
    self.store.begin(encode(value))
    entry = value['files'][0]
    self.store.chunk(entry['file_id'], 0, data)
    self.store.seal(entry['file_id'], encode({'size': len(data), 'chain': advance(ZERO_CHAIN, data)}))
    queue = AnalysisQueue(self.store, sys.executable, Path(__file__).resolve().parents[3])
    self.assertTrue(queue.step())
    with self.store.db() as db:
      summary = json.loads(db.execute('SELECT summary FROM results').fetchone()[0])
    self.assertEqual(summary['status'], 'insufficient_data')
    self.assertEqual(summary['source_commit'], 'd' * 40)
    self.assertEqual(summary['topic_counts']['carState'], 20)
    self.assertFalse(summary['road_video_present'])

  def test_dense_detail_preserves_store_and_review_budgets(self):
    import zstandard

    with full_schema() as schema:
      events = []
      start = 100_000_000_000

      def make(offset, valid=True):
        msg = schema.Event.new_message(valid=valid, logMonoTime=start+offset)
        events.append(msg)
        return msg

      make(0).init('initData').gitCommit = 'd' * 40
      make(0).init('carParams').carFingerprint = 'KIA_PV5'
      make(0).init('modelV2')
      for index in range(2400):
        stamp = index * 100_000_000
        hard = 5 <= index % 280 <= 25
        make(stamp).init('livePose').from_dict({'sensorsOK': True, 'accelerationDevice': {'x': -3.356, 'valid': True}})
        ctrl = make(stamp, valid=index != 3).init('carControl')
        ctrl.latActive, ctrl.longActive = index != 2, index != 2
        ctrl.actuators.accel = -3.456
        lead = make(stamp).init('radarState').leadOne
        lead.status, lead.radar, lead.radarTrackId = True, True, 123456
        lead.dRel, lead.vRel = (4.123, -8.789) if hard else (50.123, -1.456)
        output = make(stamp).init('carOutput').actuatorsOutput
        output.pv5SccWarningVersion, output.pv5SccWarningMonoTime = 1, start + stamp
        output.pv5SccWarningRaw, output.pv5SccWarningBaseAccel, output.accel = -1.124, -2.456, -3.789
        cs = make(stamp, valid=index != 4).init('carState')
        cs.canValid, cs.gearShifter = True, 'drive'
        cs.vEgo, cs.aEgo = (0 if index == 0 else 15.456), (-4.123 if hard else -0.321)
        cs.brakePressed = hard
        cs.wheelSpeeds.from_dict({'fl': 25.123, 'fr': 15.456, 'rl': 15.123, 'rr': 15.456})
        if index < 5:
          alerts = make(stamp).init('onroadEvents', len(FAULT_ALERTS))
          for alert, name in zip(alerts, sorted(FAULT_ALERTS), strict=True):
            alert.name, alert.noEntry = name, True

      data = zstandard.ZstdCompressor().compress(b''.join(event.to_bytes() for event in events))

    contents = {'rlog.zst': data, 'fcamera.hevc': b'video-presence-only'}
    manifest = description(contents)
    token = self.store.begin(encode(manifest))['segment_id']
    def seal(item):
      body = contents[item['name']]
      self.store.chunk(item['file_id'], 0, body)
      self.store.seal(item['file_id'], encode({'size': len(body), 'chain': advance(ZERO_CHAIN, body)}))

    log, video = manifest['files']
    seal(log)
    code = Path(__file__).resolve().parents[3]
    queue = AnalysisQueue(self.store, sys.executable, code)
    self.assertTrue(queue.step())
    full_file = queue.folder / (token + '.json')
    self.assertTrue(json.loads(full_file.read_bytes())['awaiting_media'])
    self.assertFalse(json.loads(full_file.read_bytes())['data_screen_cache_reused'])
    seal(video)
    self.assertTrue(queue.step())
    with self.store.db() as db:
      stored = db.execute('SELECT summary FROM results WHERE segment_id=?', (token,)).fetchone()[0]
    self.assertLessEqual(len(stored.encode()), 8192)
    compact = json.loads(stored)
    self.assertEqual(compact['status'], 'review_candidates')
    detail_file = queue.folder / (token + '.summary.json')
    self.assertGreater(detail_file.stat().st_size, 8192)
    detail = json.loads(detail_file.read_bytes())
    self.assertEqual(len(detail['fault_context']), len(FAULT_ALERTS))
    self.assertEqual(len(detail['review_windows']), 8)
    self.assertEqual(compact['error_codes'], detail['error_codes'])
    self.assertEqual(compact['candidates'], detail['candidates'])
    self.assertEqual(compact['review_windows'],
                     [{k: v for k, v in row.items() if k != 'driving_context'} for row in detail['review_windows']])
    full = json.loads(full_file.read_bytes())
    self.assertGreater(full_file.stat().st_size, 1024**2)
    self.assertEqual(len(full['samples']), 2399)
    self.assertTrue(full['data_screen_cache_reused'])
    self.assertFalse(full.get('awaiting_media'))
    policy = self.root / 'review-policy.json'
    policy.write_bytes(encode({'enabled': True, 'push_policy': 'analysis_only', 'archive': {'root': str(self.store.root)}}))
    command = [sys.executable, '-B', '-m', 'tools.pv5_archive.review', '--policy', str(policy), '--digest', token]
    self.assertEqual(json.loads(subprocess.check_output(command, cwd=code)), detail)
    selection = json.loads(subprocess.check_output(command + ['--window', '0'], cwd=code))
    self.assertIn('hard_deceleration', selection['selected_window']['driving_context'])
    sent = []
    dispatch = ArchiveDispatch(self.store, self.root / 'events', lambda: {'enabled': True, 'push_policy': 'analysis_only'},
                               lambda path, _: sent.append(json.loads(path.read_bytes())) or {'status': 'accepted'},
                               clock=lambda: 10000)
    dispatch.step()
    self.assertEqual([item['segment_id'] for item in sent[0]['items']], [token])

  def test_cause_cooldown_and_three_per_five_minutes_with_queued_only_timer(self):
    now, sent = [10000], []
    dispatch = ArchiveDispatch(
      self.store,
      self.root / 'events',
      lambda: {'enabled': True, 'push_policy': 'analysis_only'},
      lambda path, _: sent.append(path) or {'status': 'accepted'},
      clock=lambda: now[0],
    )
    self.result('a' * 64)
    dispatch.step()
    self.result('b' * 64)
    now[0] += 301
    dispatch.step()
    self.assertEqual(len(sent), 1)
    self.assertEqual(dispatch.next_due, 11800)
    now[0] = 11800
    dispatch.step()
    self.assertEqual(len(sent), 2)
    for index in range(5):
      self.store.analyzed(str(index) * 64, {'status': 'review_candidates', 'candidates': [], 'missing_services': [],
        'error_codes': [('canError', 'controlsMismatch', 'radarFault', 'cameraMalfunction', 'lowMemory')[index]], 'source_commit': 'a'*40})
    now[0] += 301
    dispatch.step()
    event = json.loads(sent[-1].read_bytes())
    self.assertEqual(len(event['items']), 3)
    dispatch.step()
    self.assertEqual(dispatch.next_due, now[0] + 300)

  def test_uncertain_held_and_definitely_not_sent_retryable(self):
    calls = []
    dispatch = ArchiveDispatch(
      self.store,
      self.root / 'events',
      lambda: {'enabled': True, 'push_policy': 'analysis_only'},
      lambda *_: calls.append(True) or {'status': 'uncertain'},
      clock=lambda: 10000,
    )
    self.result('a' * 64)
    dispatch.step()
    dispatch.step()
    self.assertEqual(calls, [True])
    self.store.analyzed('b'*64, {'status':'analysis_failed','candidates':[], 'missing_services':[]})
    dispatch.send = lambda *_: {'status': 'not_sent'}
    dispatch.clock = lambda: 12000
    dispatch.step()
    with self.store.db() as db:
      self.assertEqual(db.execute('SELECT notified FROM results WHERE segment_id=?', ('b' * 64,)).fetchone()[0], 0)
    self.assertEqual(dispatch.next_due, 12060)


if __name__ == '__main__':
  unittest.main()
