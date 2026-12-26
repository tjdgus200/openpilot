from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, call, patch

from openpilot.system.manager import park_memory


NS = 1_000_000_000


class TestParkMemoryEvidence(TestCase):
  def setUp(self):
    clock = patch.object(park_memory.time, 'monotonic_ns', return_value=0)
    self.clock = clock.start()
    self.addCleanup(clock.stop)
    reader = patch.object(park_memory, '_read_proc', side_effect=self.read_proc)
    self.reader = reader.start()
    self.addCleanup(reader.stop)
    self.events = Mock()
    self.reader_data = {}
    self.processes = {}
    self.evidence = park_memory.ParkMemoryEvidence(self.events)

  def read_proc(self, path, limit):
    return self.reader_data.get(path, b'')[:limit]

  def observe(self, time_s, phase, *, device_s=None, preparing=False, percent=98):
    self.evidence.observe(self.processes, int(time_s * NS), int((time_s if device_s is None else device_s) * NS),
                          started=phase in ('running', 'telemetry_park'), parked_offroad=phase == 'park_offroad',
                          telemetry_only=phase == 'telemetry_park', wake_preparing=preparing, memory_usage_percent=percent)

  def records(self):
    return [entry.kwargs for entry in self.events.call_args_list]

  def test_deep_park_logs_before_retirement_and_waits_for_a_later_sample(self):
    self.reader_data = {'/proc/meminfo': b'MemTotal: 4096 kB\nMemAvailable: 82 kB\n',
                        '/proc/vmstat': b'oom_kill 2\n',
                        '/proc/128/stat': b'128 (p ) malformed) S ' + b'0 ' * 18 + b'8192 0\n'}
    self.processes = {
      'modeld': SimpleNamespace(proc=SimpleNamespace(pid=128, exitcode=None), shutting_down=False),
      'unrelated': SimpleNamespace(proc=SimpleNamespace(pid=129, exitcode=None), shutting_down=False),
    }
    self.observe(1, 'running')
    self.reader.assert_not_called()
    self.observe(2, 'park_offroad')
    self.reader_data['/proc/vmstat'] = b'oom_kill 3\n'
    self.reader_data['/proc/meminfo'] = b'MemAvailable: 840 kB\n'
    self.processes['modeld'].proc.exitcode = -9
    self.processes['modeld'].shutting_down = True
    self.observe(7, 'park_offroad')
    self.observe(8, 'park_offroad', device_s=2)
    self.assertEqual(self.events.call_count, 1)
    self.observe(8, 'park_offroad', percent=82)
    self.observe(9, 'park_offroad')
    before, after = self.records()
    self.assertEqual(self.events.call_args.args, ('pv5_park_memory',))
    self.assertEqual((before['transition'], before['sample'], after['sample']), ('park_offroad', 'before', 'after'))
    self.assertEqual((before['mem_available_kb'], after['mem_available_kb']), (82, 840))
    self.assertEqual((before['memory_usage_percent'], after['memory_usage_percent']), (98, 82))
    self.assertEqual((before['kernel_oom_kill_count'], after['kernel_oom_kill_count'], after['kernel_oom_kill_delta']), (2, 3, 1))
    self.assertEqual(before['processes'], {'modeld': {'pid': 128, 'exit_code': None, 'start_ticks': 8192, 'stopping': False}})
    self.assertEqual(after['processes'], {'modeld': {'pid': 128, 'exit_code': -9, 'start_ticks': None, 'stopping': True}})
    self.assertEqual(self.reader.call_args_list, [call('/proc/meminfo', 4096), call('/proc/vmstat', 16384),
                                                 call('/proc/128/stat', 1024), call('/proc/meminfo', 4096), call('/proc/vmstat', 16384)])

  def test_telemetry_wake_records_newly_started_owners_after_preparation(self):
    self.observe(1, 'telemetry_park')
    self.observe(7, 'telemetry_park')
    self.observe(8, 'running', percent=70)
    self.observe(9, 'running', preparing=True, percent=91)
    self.observe(23, 'running', percent=98)
    self.observe(24, 'running', percent=99, device_s=23)
    self.assertEqual(self.events.call_count, 4)
    self.processes['camerad'] = SimpleNamespace(proc=SimpleNamespace(pid=131, exitcode=None), shutting_down=False)
    self.reader_data['/proc/131/stat'] = b'131 (camera) S ' + b'0 ' * 18 + b'90 0\n'
    self.observe(33, 'running', percent=80)
    before, pressure, after = self.records()[-3:]
    self.assertEqual((pressure['sample'], pressure['memory_usage_percent']), ('pressure', 91))
    self.assertEqual((before['transition'], before['processes']), ('telemetry_wake', {}))
    self.assertEqual((after['transition'], after['after_status'], after['processes']['camerad']['start_ticks']),
                     ('telemetry_wake', 'observed', 90))
    self.assertEqual((after['peak_memory_usage_percent'], after['peak_device_elapsed_ms']), (98, 15000))

  def test_rapid_transitions_are_rate_limited_and_superseded_pairs_are_labeled(self):
    self.observe(1, 'running')
    self.observe(2, 'telemetry_park', percent=70)
    self.observe(2.1, 'telemetry_park', percent=98)
    self.assertEqual(self.reader.call_count, 2)
    self.observe(2.2, 'running', device_s=2.1, percent=100)
    self.assertEqual(self.reader.call_count, 4)
    self.observe(3, 'telemetry_park', percent=88)
    self.observe(4, 'running')
    records = self.records()
    self.assertEqual([(entry['transition'], entry['after_status']) for entry in records],
                     [('telemetry_park', None), ('telemetry_park', 'superseded'),
                      ('telemetry_wake', None), ('telemetry_wake', 'superseded')])
    self.assertEqual((records[1]['peak_memory_usage_percent'], records[1]['peak_device_elapsed_ms']), (98, 100))
    self.observe(32, 'telemetry_park')
    self.assertEqual(self.events.call_count, 5)

  def test_stale_or_out_of_order_device_stamps_do_not_read_proc(self):
    self.observe(3, 'running')
    self.observe(4, 'park_offroad', device_s=2)
    self.observe(5, 'park_offroad', device_s=6)
    self.observe(6, 'offroad', device_s=0)
    self.observe(7, 'running')
    self.reader.assert_not_called()

  def test_repeat_post_wake_remains_bounded_when_preparation_never_ends(self):
    self.observe(3, 'park_offroad')
    self.observe(9, 'park_offroad')
    self.observe(10, 'running', percent=60)
    self.observe(21, 'running', preparing=True, percent=90)
    self.assertEqual(self.events.call_count, 3)
    self.observe(41, 'running', preparing=True, percent=99)
    after = self.records()[-1]
    self.assertEqual((after['transition'], after['after_status'], after['wake_preparing']),
                     ('park_offroad_wake', 'window_elapsed', True))
    self.assertEqual((after['peak_memory_usage_percent'], after['peak_device_elapsed_ms']), (90, 11000))
    self.assertIsNone(after['kernel_oom_kill_delta'])

  def test_missing_truncated_and_reset_counters_are_unknown(self):
    self.reader_data = {'/proc/meminfo': b'MemAvailable: 19 MB\n',
                        '/proc/vmstat': b'oom_kill 7\n'}
    self.observe(2, 'park_offroad')
    self.reader_data['/proc/vmstat'] = b'oom_kill 2\n'
    self.reader_data['/proc/meminfo'] = b'MemAvailable: 4200 kB'
    self.observe(8, 'park_offroad', percent=101)
    before, after = self.records()
    self.assertIsNone(before['mem_available_kb'])
    self.assertIsNone(after['mem_available_kb'])
    self.assertIsNone(after['memory_usage_percent'])
    self.assertEqual(after['kernel_oom_kill_count'], 2)
    self.assertIsNone(after['kernel_oom_kill_delta'])

  def test_time_budget_stops_optional_proc_reads(self):
    self.clock.side_effect = [0, 3_000_000, 3_000_000]
    self.observe(1, 'park_offroad')
    self.reader.assert_called_once_with('/proc/meminfo', 4096)
    self.assertFalse(self.records()[0]['process_sampling_complete'])
    self.assertIsNone(self.records()[0]['kernel_oom_kill_count'])

  def test_log_failures_do_not_escape_or_retry_each_poll(self):
    self.events.side_effect = RuntimeError('test log failure')
    self.observe(2, 'telemetry_park')
    self.observe(8, 'telemetry_park')
    self.observe(9, 'telemetry_park')
    self.assertEqual(self.events.call_count, 2)
