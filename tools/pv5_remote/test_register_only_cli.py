import io
import os
import sys
import unittest
from contextlib import redirect_stderr
from types import ModuleType
from unittest.mock import Mock, patch

from tools.pv5_remote import register_park


class RegisterOnlyCliTests(unittest.TestCase):
  def setUp(self):
    self.enrollment = ModuleType('tools.pv5_remote.park_enrollment')
    self.enrollment.register_only = Mock(return_value=0)
    self.enterContext(patch.dict(sys.modules, {self.enrollment.__name__: self.enrollment}))
    self.enterContext(patch.dict(os.environ, {}, clear=True))
    self.legacy = self.enterContext(patch.object(register_park, 'enroll', return_value=0))

  def run_cli(self, *args):
    stderr = io.StringIO()
    with patch.object(sys, 'argv', ['register_park.py', *args]), redirect_stderr(stderr):
      result = register_park.main()
    return result, stderr.getvalue()

  def test_register_only_dispatches_without_legacy_enrollment(self):
    self.enrollment.register_only.return_value = 7
    self.assertEqual(self.run_cli('--register-only'), (7, ''))
    self.enrollment.register_only.assert_called_once_with()
    self.legacy.assert_not_called()

  def test_register_only_rejects_ssh_environment_before_enrollment(self):
    for name in ('SSH_CONNECTION', 'SSH_CLIENT', 'SSH_TTY'):
      with self.subTest(name=name), patch.dict(os.environ, {name: 'fixture'}):
        self.assertEqual(
          self.run_cli('--register-only'),
          (1, 'Park registration stopped: local_terminal_required\n'),
        )
    self.enrollment.register_only.assert_not_called()
    self.legacy.assert_not_called()

  def test_register_only_reports_errors_without_leaking_unsafe_details(self):
    errors = (
      (OSError('fixture secret path /data/private'), 'OSError'),
      (ValueError('fixture secret value: abc'), 'ValueError'),
      (RuntimeError('registration_already_running'), 'registration_already_running'),
    )
    for error, safe_reason in errors:
      with self.subTest(error=type(error).__name__):
        self.enrollment.register_only.side_effect = error
        self.assertEqual(
          self.run_cli('--register-only'),
          (1, f'Park registration stopped: {safe_reason}\n'),
        )
    self.legacy.assert_not_called()

  def test_without_flag_preserves_legacy_dispatch(self):
    self.legacy.return_value = 6
    self.assertEqual(self.run_cli(), (6, ''))
    self.legacy.assert_called_once_with()
    self.enrollment.register_only.assert_not_called()


if __name__ == '__main__':
  unittest.main()
