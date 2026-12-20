from types import SimpleNamespace
import unittest

from openpilot.selfdrive.controls.lib.pv5_collision_chime import CollisionChimeRequest


MS = 1_000_000
START = 1_000 * MS


class TestCollisionChimeRequest(unittest.TestCase):
  def setUp(self):
    self.chime = CollisionChimeRequest()

  def update(self, time_ms, alert='', sound='none', *, status=None, sample_ms=None, valid=True, dm=False):
    if status is None:
      status = 'critical' if alert else 'normal'
    state = SimpleNamespace(alertType=alert, alertSound=sound, alertStatus=status)
    now = START + time_ms * MS
    stamp = now if sample_ms is None else START + sample_ms * MS
    return self.chime.update(state, stamp, now, valid=valid, dm_active=dm)

  def test_all_five_collision_alerts_hold_original_stamp(self):
    for alert, sound in (
      ('pv5CollisionRisk/permanent', 'prompt'),
      ('pv5SccDecel/warning', 'prompt'),
      ('fcw/permanent', 'stopStop'),
      ('aeb/permanent', 'stopStop'),
      ('stockAeb/permanent', 'stopStop'),
    ):
      with self.subTest(alert=alert):
        self.chime = CollisionChimeRequest()
        self.assertEqual(self.update(0, alert, sound), START)
        self.assertEqual(self.update(50, alert, sound), START)
        self.assertEqual(self.update(150, alert, sound), START)
        for time_ms in (151, 200, 1000, 2500):
          self.assertEqual(self.update(time_ms, alert, sound), 0)

  def test_short_alert_crosses_send_phase(self):
    self.assertEqual(self.update(0, 'fcw/permanent', 'stopStop'), START)
    self.assertEqual(self.update(10), START)
    self.assertEqual(self.update(49), START)
    self.assertEqual(self.update(151), 0)

  def test_informational_alert_preserves_pending_edge_through_all_send_phases(self):
    for phase in range(1, 51):
      with self.subTest(phase=phase):
        self.chime = CollisionChimeRequest()
        self.assertEqual(self.update(0, 'pv5CollisionRisk/permanent', 'prompt'), START)
        if phase < 35:
          self.assertEqual(self.update(phase, 'pv5CollisionRisk/permanent', 'prompt'), START)
          self.assertEqual(self.update(35, 'systemReady/permanent', 'systemReady', status='normal'), START)
        else:
          self.assertEqual(self.update(35, 'systemReady/permanent', 'systemReady', status='normal'), START)
          self.assertEqual(self.update(phase, 'systemReady/permanent', 'systemReady', status='normal'), START)
        self.assertEqual(self.update(51, 'systemReady/permanent', 'systemReady', status='normal', sample_ms=35 if phase < 35 else phase), 0)

  def test_informational_allowlist_cannot_create_or_extend_edge(self):
    self.assertEqual(self.update(0, 'systemReady/permanent', 'systemReady', status='normal'), 0)
    self.assertEqual(self.update(1, 'pv5SccDecel/warning', 'prompt'), START + MS)
    self.assertEqual(self.update(36, 'pv5SccDecelInfo/warning', status='normal'), START + MS)
    self.assertEqual(self.update(51, 'systemReady/permanent', 'systemReady', status='normal'), START + MS)
    self.assertEqual(self.update(52, 'systemReady/permanent', 'systemReady', status='normal'), 0)

  def test_informational_handoff_still_yields_to_warning_or_fault(self):
    for alert, sound, status, dm, valid in (
      ('driverDistracted1/permanent', 'none', 'normal', False, True),
      ('takeover/warning', 'promptRepeat', 'normal', False, True),
      ('ldw/permanent', 'prompt', 'userPrompt', False, True),
      ('impactDashcamReboot/immediateDisable', 'warningImmediate', 'critical', False, True),
      ('controlsTimeout/immediateDisable', 'warningImmediate', 'critical', False, True),
      ('systemReady/permanent', 'systemReady', 'normal', True, True),
      ('systemReady/permanent', 'systemReady', 'normal', False, False),
    ):
      with self.subTest(alert=alert, dm=dm, valid=valid):
        self.chime = CollisionChimeRequest()
        self.assertEqual(self.update(0, 'pv5CollisionRisk/permanent', 'prompt'), START)
        self.assertEqual(self.update(35, 'systemReady/permanent', 'systemReady', status='normal'), START)
        self.assertEqual(self.update(40, alert, sound, status=status, dm=dm, valid=valid), 0)
        self.assertEqual(self.update(45, 'systemReady/permanent', 'systemReady', status='normal'), 0)

  def test_qualified_scc_and_off_cruise_pulses_can_escalate_after_silence(self):
    for alert, quiet in (
      ('pv5CollisionRisk/permanent', 'pv5CollisionRiskSilent/permanent'),
      ('pv5SccDecel/warning', 'pv5SccDecelSilent/warning'),
    ):
      with self.subTest(alert=alert):
        self.chime = CollisionChimeRequest()
        self.assertEqual(self.update(0, alert, 'prompt'), START)
        self.assertEqual(self.update(50, quiet), START)
        self.assertEqual(self.update(170, quiet), 0)
        self.assertEqual(self.update(180, alert, 'prompt'), START + 180 * MS)
        self.assertEqual(self.update(230, alert, 'prompt'), START + 180 * MS)
        self.assertEqual(self.update(331, alert, 'prompt'), 0)

  def test_fcw_to_aeb_escalates_but_aeb_alias_and_fcw_reappearance_do_not(self):
    self.assertEqual(self.update(0, 'fcw/permanent', 'stopStop'), START)
    self.assertEqual(self.update(180, 'aeb/permanent', 'stopStop'), START + 180 * MS)
    self.assertEqual(self.update(220, 'stockAeb/permanent', 'stopStop'), START + 180 * MS)
    self.assertEqual(self.update(331, 'stockAeb/permanent', 'stopStop'), 0)
    self.assertEqual(self.update(380, 'fcw/permanent', 'stopStop'), 0)

  def test_fresh_quiet_interval_rearms_an_independent_incident(self):
    self.assertEqual(self.update(0, 'fcw/permanent', 'stopStop'), START)
    for time_ms in (10, 60, 110, 160):
      self.update(time_ms)
    self.assertEqual(self.update(170, 'fcw/permanent', 'stopStop'), START + 170 * MS)

  def test_faults_or_preemption_cancel_and_do_not_rearm(self):
    for mode in ('invalid', 'old', 'future', 'reversed', 'dm', 'unrelated'):
      with self.subTest(mode=mode):
        self.chime = CollisionChimeRequest()
        alert = 'fcw/permanent'
        self.assertEqual(self.update(10, alert, 'stopStop'), START + 10 * MS)
        stamp = None
        if mode == 'old':
          stamp = -101
        elif mode == 'future':
          stamp = 201
        elif mode == 'reversed':
          stamp = 0
        other = mode == 'unrelated'
        self.assertEqual(self.update(50, 'driverUnresponsive3/permanent' if other else alert,
                                     'warningImmediate' if other else 'stopStop',
                                     sample_ms=stamp, valid=mode != 'invalid', dm=mode == 'dm'), 0)
        self.assertEqual(self.update(60, alert, 'stopStop'), 0)

  def test_dm_owned_first_edge_does_not_play_after_dm_clears(self):
    self.assertEqual(self.update(10, 'aeb/permanent', 'stopStop', dm=True), 0)
    self.assertEqual(self.update(20, 'aeb/permanent', 'stopStop'), 0)

  def test_only_exact_audible_critical_ids_qualify(self):
    for alert, sound, status in (
      ('pv5CollisionRiskSilent/permanent', 'none', 'critical'),
      ('pv5SccDecelSilent/warning', 'none', 'critical'),
      ('pv5SccDecelInfo/warning', 'none', 'normal'),
      ('fcw/permanent', 'none', 'critical'),
      ('fcw/permanent', 'stopStop', 'userPrompt'),
      ('fcw/warning', 'stopStop', 'critical'),
      ('stockFcw/permanent', 'stopStop', 'critical'),
      ('impactDetected/permanent', 'prompt', 'critical'),
      ('driverDistracted3/warning', 'warningImmediate', 'critical'),
      ('controlsTimeout/immediateDisable', 'stopStop', 'critical'),
    ):
      with self.subTest(alert=alert, sound=sound, status=status):
        self.chime = CollisionChimeRequest()
        self.assertEqual(self.update(0, alert, sound, status=status), 0)

  def test_repeated_stamp_cannot_create_a_second_edge(self):
    self.assertEqual(self.update(0, 'fcw/permanent', 'stopStop'), START)
    self.assertEqual(self.update(30, 'stockAeb/permanent', 'stopStop', sample_ms=0), START)
    self.assertEqual(self.update(151, 'stockAeb/permanent', 'stopStop', sample_ms=0), 0)
