import os

import pytest

from openpilot.system.parkview import admission


NOW = 10_000_000_000
BOOT = 20_000_000_000


@pytest.fixture
def lease_path(tmp_path, monkeypatch):
  if not hasattr(os, 'O_NOFOLLOW'):
    pytest.skip('private POSIX runtime leases require no-follow open')
  directory = tmp_path / 'private'
  monkeypatch.setattr(admission, '_LEASE_DIR', directory)
  return directory / admission._LEASE_NAME


def test_missing_expired_boot_mono_and_revoked_lease(lease_path):
  assert not admission.park_view_connection_allowed(NOW, BOOT)
  lease = admission.ParkViewAdmissionLease()
  assert lease.publish((NOW + 20, BOOT + 20), NOW, BOOT)
  assert admission.park_view_connection_allowed(NOW + 19, BOOT + 19)
  assert not admission.park_view_connection_allowed(NOW + 20, BOOT + 19)
  assert not admission.park_view_connection_allowed(NOW + 19, BOOT + 20)
  lease.revoke()
  assert not lease_path.exists()
  assert not admission.park_view_connection_allowed(NOW, BOOT)


def test_no_refresh_or_revival_without_new_witness(lease_path):
  lease = admission.ParkViewAdmissionLease()
  deadline = NOW + 100, BOOT + 100
  assert lease.publish(deadline, NOW, BOOT)
  inode = lease_path.stat().st_ino
  assert lease.publish((deadline[0], deadline[1] + 5), NOW + 1, BOOT + 6)
  assert lease_path.stat().st_ino == inode
  assert not lease.publish((deadline[0], deadline[1] + 100), NOW + 1, BOOT + 101)
  lease.revoke()
  assert not lease.publish((deadline[0], deadline[1] + 100), NOW + 1, BOOT + 101)
  assert lease.publish((deadline[0] + 1, deadline[1] + 100), NOW + 1, BOOT + 101)


def test_insecure_or_damaged_lease_denies_access(lease_path):
  lease = admission.ParkViewAdmissionLease()
  assert lease.publish((NOW + 100, BOOT + 100), NOW, BOOT)
  lease_path.chmod(0o644)
  assert not admission.park_view_connection_allowed(NOW, BOOT)
  lease_path.chmod(0o600)
  lease_path.write_bytes(b'damaged')
  assert not admission.park_view_connection_allowed(NOW, BOOT)
  lease_path.unlink()
  lease_path.symlink_to('/dev/null')
  assert not admission.park_view_connection_allowed(NOW, BOOT)
  lease_path.parent.chmod(0o755)
  assert not lease.publish((NOW + 101, BOOT + 101), NOW, BOOT)
  assert not admission.park_view_connection_allowed(NOW, BOOT)


def test_manager_restart_removes_the_previous_grant(lease_path):
  first = admission.ParkViewAdmissionLease()
  assert first.publish((NOW + 100, BOOT + 100), NOW, BOOT)
  assert lease_path.is_file()
  admission.ParkViewAdmissionLease().revoke()
  assert not admission.park_view_connection_allowed(NOW, BOOT)


def test_repeat_park_without_connections_and_failed_publish(lease_path, monkeypatch):
  lease = admission.ParkViewAdmissionLease()
  for i in range(50):
    assert lease.publish((NOW + 20 + i, BOOT + 20 + i), NOW + i, BOOT + i)
    assert list(lease_path.parent.iterdir()) == [lease_path]
    lease.revoke()
    assert not list(lease_path.parent.iterdir())
  with monkeypatch.context() as m:
    def fail_write(*_args):
      raise OSError('simulated tmpfs write failure')

    m.setattr(admission.os, 'write', fail_write)
    assert not lease.publish((NOW + 1_000, BOOT + 1_000), NOW, BOOT)
  assert not list(lease_path.parent.iterdir())
  assert not admission.park_view_connection_allowed(NOW, BOOT)
