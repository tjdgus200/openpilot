from types import SimpleNamespace
from unittest.mock import patch

from openpilot.system.pv5_incidents.core import Pending, encode
from openpilot.system.pv5_incidents.memory_pressure import FIXED_FIELDS, validate_memory
from openpilot.system.pv5_incidents.memory_sender import MemorySender
from tools.pv5_incidents.receiver import Inbox


COMMIT = 'b' * 40


class Topics(dict):
  def __init__(self, now, **topics):
    super().__init__(topics)
    self.logMonoTime = dict.fromkeys(topics, int(now * 1e9))
    self.valid = dict.fromkeys(topics, True)
    self.alive = dict.fromkeys(topics, True)
    self.reads = 0

  def update(self, timeout):
    assert timeout == 0
    self.reads += 1


def sender():
  reporter = SimpleNamespace(proof=SimpleNamespace(pv5=True), source=COMMIT, previous=set())
  return MemorySender(reporter)


def device_state(now, percent):
  return Topics(now, deviceState=SimpleNamespace(memoryUsagePercent=percent))


def proc_log(now, *managed_names):
  procs = [SimpleNamespace(pid=pid + 1, name='python3', memPss=(pid + 1) * 2**20,
                           memPssMonoTime=int(now * 1e9)) for pid in range(len(managed_names))]
  managed = [SimpleNamespace(pid=pid + 1, name=name, running=True) for pid, name in enumerate(managed_names)]
  return Topics(now, procLog=SimpleNamespace(procs=procs), managerState=SimpleNamespace(processes=managed))


def collect(memory, now, percent, procs):
  with patch('openpilot.system.pv5_incidents.memory_sender.time.monotonic', return_value=now), \
       patch('openpilot.system.pv5_incidents.memory_sender.time.time', return_value=1000 + now):
    memory.collect(device_state(now, percent), procs, now)


def test_threshold_bypasses_periodic_and_coalesces_delayed_typed_warning():
  memory = sender()
  procs = proc_log(100., 'modeld')
  collect(memory, 100., 85, procs)
  collect(memory, 101., 90, procs)
  assert len(memory.queue) == 1
  collect(memory, 102., 91, procs)  # Reuse the still-fresh log from the 85% snapshot.
  assert len(memory.queue) == 2
  memory.reporter.previous = {('lowMemory', 2)}
  later = proc_log(104., 'modeld')
  collect(memory, 104., 91, later)
  assert later.reads == 0
  assert len(memory.queue) == 2
  capture = validate_memory(memory.queue[-1][1])
  assert capture['captured_at'] == 1102
  assert capture['fact']['usage_percent'] == 91
  assert capture['fact']['pss'][0]['age_ms'] == 2000


def test_empty_warning_retries_and_sustained_warning_has_one_follow_up():
  memory = sender()
  collect(memory, 99., 89, proc_log(99., 'modeld'))
  empty = proc_log(100.)
  collect(memory, 100., 97, empty)
  usable = proc_log(101., 'proclogd', 'modeld', 'ui')
  collect(memory, 100.5, 97, empty)
  assert empty.reads == 1 and len(memory.queue) == 1
  collect(memory, 101., 97, usable)
  assert len(memory.queue) == 2
  rich = proc_log(115., 'proclogd', 'modeld', 'ui', 'pv5_basemap_install', 'pv5_park_view')
  collect(memory, 114.5, 97, usable)
  collect(memory, 115., 97, rich)
  assert len(memory.queue) == 3
  assert [sample['name'] for sample in validate_memory(memory.queue[-1][1])['fact']['pss']] == [
    'other', 'other', 'ui', 'modeld', 'proclogd',
  ]
  collect(memory, 120., 97, proc_log(120., 'modeld'))
  collect(memory, 414., 97, proc_log(414., 'modeld'))
  assert len(memory.queue) == 3
  collect(memory, 415., 97, proc_log(415., 'modeld'))
  assert len(memory.queue) == 4


def test_typed_edge_after_pressure_recovers_and_recross_after_clear():
  memory = sender()
  collect(memory, 100., 85, proc_log(100., 'modeld'))
  memory.reporter.previous = {('lowMemory', 2)}
  collect(memory, 105., 89, proc_log(105., 'modeld'))
  assert len(memory.queue) == 2
  collect(memory, 107., 92, proc_log(107., 'modeld'))  # Same episode, reversed arrival order.
  assert len(memory.queue) == 2
  memory.reporter.previous = set()
  collect(memory, 115., 90, proc_log(115., 'modeld'))
  collect(memory, 122., 90, proc_log(122., 'modeld'))
  assert len(memory.queue) == 2  # The sustained-pressure follow-up was cancelled.
  collect(memory, 123., 92, proc_log(123., 'modeld'))
  assert len(memory.queue) == 3


def test_pending_uses_closest_same_known_commit_only_and_leaves_notifications_unchanged(tmp_path):
  inbox = Inbox(tmp_path / 'incidents.db')
  now = 1000
  pending = Pending()
  for code, commit in [('lowMemory', COMMIT), ('lowMemory', 'unknown'), ('lowMemory', 'a' * 40), ('overheat', COMMIT)]:
    pending.add({'vehicle': 'KIA_PV5', 'kind': 'system_alert', 'process': 'selfdrived', 'code': code,
                 'source_commit': commit, 'severity': 2}, now)
  inbox.accept(encode(pending.batch(now)), now)
  for i, (offset, commit) in enumerate([(0, 'c' * 40), (0, 'unknown'), (-5, COMMIT), (2, COMMIT), (6, 'a' * 40)]):
    inbox.accept(encode({'format': 2, 'id': f'{i:032x}', 'captured_at': now + offset,
                         'fact': {**FIXED_FIELDS, 'source_commit': commit, 'usage_percent': 94,
                                  'pss': [{'name': 'modeld', 'bytes': 5 << 20, 'age_ms': 23}]}}), now)
  rows = inbox.pending(now)
  assert len(rows) == 3
  matched = [row for row in rows if 'nearby_memory' in row]
  assert len(matched) == 1 and matched[0]['fact']['source_commit'] == COMMIT
  assert matched[0]['nearby_memory'] == {
    'match': 'approximate_time_and_source', 'captured_at': 1002, 'offset_seconds': 2, 'usage_percent': 94,
    'pss': [{'name': 'modeld', 'mib': 5.0, 'age_ms': 23}],
  }
  assert len(inbox.notifications()) == 4
  assert all('nearby_memory' not in row for row in inbox.notifications())
