"""PC inbox saturation coverage using a local synthetic SQLite database."""
import hashlib
from pathlib import Path
import tempfile
import unittest

from openpilot.system.pv5_incidents.core import MAX_AGE, encode
from tools.pv5_incidents.receiver import Inbox


NOW = 4_000_000
OLD = NOW - 30 * MAX_AGE


def incident(index, stamp, *, code='modeldLagging', kind='system_alert', revision=1):
  fact = {'vehicle': 'KIA_PV5', 'kind': kind, 'process': 'selfdrived', 'code': code,
          'source_commit': f'{index:040x}', 'severity': 2}
  return {'id': f'{index:032x}', 'revision': revision, 'count': revision,
          'first': stamp, 'last': stamp, 'fact': fact}


def batch(*rows):
  return encode({'format': 1, 'rows': rows, 'evicted': 0, 'rejected': 0})


def digest(row):
  return hashlib.sha256(encode(row['fact'])).hexdigest()


class ReceiverBacklogTest(unittest.TestCase):
  def setUp(self):
    tmp = tempfile.TemporaryDirectory()
    self.addCleanup(tmp.cleanup)
    self.inbox = Inbox(Path(tmp.name) / 'inbox.db')

  def seed_historical(self):
    rows = [incident(index, OLD) for index in range(64)]
    for row in rows:
      self.inbox.accept(batch(row), OLD)
    return rows

  def test_fresh_mixed_batch_passes_historical_backlog_and_preserves_receipts(self):
    old = self.seed_historical()
    self.inbox.mark_notified([digest(old[0])])
    ordinary = incident(64, NOW, code='wrongGear')
    other_fault = incident(65, NOW)
    memory = incident(66, NOW, code='lowMemory')
    crash = incident(67, NOW, code=-9, kind='process_exit')
    data = batch(ordinary, other_fault, memory, crash)
    fresh = {digest(row) for row in (other_fault, memory, crash)}

    with self.assertRaisesRegex(ValueError, 'inbox_full'):
      self.inbox.accept(data, NOW)
    to_archive = [digest(row) for row in old[56:]]
    with self.inbox.open() as db:
      before = {row['digest']: dict(row) for row in db.execute('SELECT * FROM incidents')}
      seen = [tuple(row) for row in db.execute('SELECT * FROM seen ORDER BY rowid')]
    self.assertEqual(self.inbox.archive_stale(to_archive, NOW), len(to_archive))
    with self.inbox.open() as db:
      self.assertEqual([tuple(row) for row in db.execute('SELECT * FROM seen ORDER BY rowid')], seen)

    self.assertEqual(self.inbox.accept(data, NOW), {'accepted': hashlib.sha256(data).hexdigest()})
    self.assertEqual(self.inbox.accept(data, NOW + 1), {'accepted': hashlib.sha256(data).hexdigest()})
    self.inbox = Inbox(self.inbox.path)
    with self.inbox.open() as db:
      live = {row['digest']: dict(row) for row in db.execute('SELECT * FROM incidents')}
      stored = {row['digest']: dict(row) for row in db.execute('SELECT * FROM archived_incidents')}
    self.assertEqual(set(stored), set(to_archive))
    self.assertEqual({d: (live | stored)[d] for d in before}, before)
    self.assertEqual(set(live) - set(before), fresh)
    self.assertTrue(all(live[d]['total'] == 1 for d in fresh))
    self.assertEqual({row['digest'] for row in self.inbox.archived()}, set(to_archive))
    self.assertEqual([row['digest'] for row in self.inbox.pending(NOW)], [digest(row) for row in old[:3]])
    notices = {row['digest'] for row in self.inbox.notifications()}
    self.assertTrue(notices.isdisjoint(fresh | set(to_archive) | {digest(old[0])}))
    delivered = set()
    for _ in range(8):
      self.assertTrue(notices.isdisjoint(delivered))
      self.inbox.mark_notified(list(notices))
      delivered.update(notices)
      notices = {row['digest'] for row in self.inbox.notifications()}
    self.assertFalse(notices)
    self.assertEqual(delivered, set(live) - {digest(old[0])})

    # An archived replay remains suppressed after seen expires. A genuinely new
    # observation of the same fact is stored separately in the live inbox.
    replay = batch(old[-1])
    self.assertEqual(self.inbox.accept(replay, NOW + 1), {'accepted': hashlib.sha256(replay).hexdigest()})
    fresh_same_fact = old[-1] | {'id': f'{68:032x}', 'first': NOW + 2, 'last': NOW + 2}
    self.inbox.accept(batch(fresh_same_fact), NOW + 2)
    self.inbox.accept(replay, NOW + 3)
    self.assertEqual([row['digest'] for row in self.inbox.notifications()], [digest(fresh_same_fact)])
    with self.inbox.open() as db:
      row = db.execute('SELECT total, first, last FROM incidents WHERE digest=?', (digest(fresh_same_fact),)).fetchone()
      self.assertEqual(tuple(row), (1, NOW + 2, NOW + 2))

  def test_archive_rejects_ineligible_selection_atomically(self):
    eligible, notified, leased, reported, receipted = [
      incident(index, OLD, revision=2) for index in range(5)
    ]
    recent = incident(5, NOW - 7 * MAX_AGE + 1)
    self.inbox.accept(batch(eligible, notified, leased, reported, receipted, recent), OLD)
    self.inbox.mark_notified([digest(notified)])
    self.inbox.pending(OLD, claim=True)
    self.inbox.complete(digest(reported), 1, 'Fixture report', '123456789012345678', OLD)
    with self.inbox.open() as db:
      db.execute('UPDATE incidents SET lease_until=0 WHERE digest=?', (digest(eligible),))
      db.execute('INSERT INTO reports VALUES(?,?,?,?)',
                 (digest(receipted), 'Fixture receipt', OLD, '123456789012345679'))
    for blocked in (notified, leased, reported, receipted, recent, incident(100, OLD)):
      with self.subTest(blocked=blocked['id']), self.assertRaisesRegex(ValueError, 'archive_ineligible'):
        self.inbox.archive_stale([digest(eligible), digest(blocked)], NOW)
    self.assertEqual(self.inbox.archived(), [])
    self.assertEqual(self.inbox.archive_stale([digest(eligible)], NOW), 1)

  def test_historical_storage_is_bounded_without_discarding_rows(self):
    for start in (0, 64):
      rows = [incident(index, OLD) for index in range(start, start + 64)]
      for row in rows:
        self.inbox.accept(batch(row), OLD)
      self.assertEqual(self.inbox.archive_stale([digest(row) for row in rows], NOW), 64)
    more = incident(128, OLD)
    self.inbox.accept(batch(more), OLD)
    with self.assertRaisesRegex(ValueError, 'archive_full'):
      self.inbox.archive_stale([digest(more)], NOW)
    self.assertEqual(len(self.inbox.archived()), 128)
    self.assertEqual(self.inbox.pending(NOW)[0]['digest'], digest(more))
    self.assertLessEqual(self.inbox.path.stat().st_size, 2 * 1024 * 1024)
