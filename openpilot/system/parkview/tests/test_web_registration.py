import concurrent.futures
import re

import pytest

from openpilot.system.parkview import config, web_registration as reg


@pytest.fixture
def roots(tmp_path, monkeypatch):
  monkeypatch.setattr(config, "ROOT", tmp_path / "viewer")
  monkeypatch.setattr(reg, "RUNTIME", tmp_path / "run")
  return config.HotspotStore(config.ROOT)


def test_web_arm_is_separate_from_claim_and_never_replaces_phone(roots):
  assert reg.display_code() is None
  with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
    a, b = pool.map(reg.start_challenge, ["owner", "owner"])
  assert a == b and re.fullmatch("[0-9a-f]{32}", a)
  code = reg.display_code()
  assert re.fullmatch("[0-9]{6}", code) and not roots.file.exists()
  with pytest.raises(PermissionError):
    reg.confirm_challenge("other", a, code)
  with pytest.raises(PermissionError):
    reg.confirm_challenge("owner", "0" * 32, code)
  with pytest.raises(BlockingIOError):
    reg.start_challenge("other")
  assert not roots.file.exists()
  fingerprint = reg.confirm_challenge("owner", a, code)
  assert fingerprint == roots.fingerprint() and reg.display_code() is None
  expiry = roots.read_auth()["pair_until"]
  assert reg.confirm_challenge("owner", a, code) == fingerprint
  assert roots.read_auth()["pair_until"] == expiry
  vehicle = roots.read_pair()["vehicle"]
  with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
    results = list(pool.map(lambda refresh: roots.claim(vehicle, refresh), ["a" * 43, "b" * 43]))
  assert sorted(results) == [False, True]
  before = roots.auth_file.read_bytes()
  with pytest.raises(FileExistsError):
    reg.start_challenge("owner")
  assert roots.auth_file.read_bytes() == before


def test_bad_attempts_and_expiry_cannot_be_reset_by_restart(roots, monkeypatch):
  now = [1000.]
  monkeypatch.setattr(reg.time, "monotonic", lambda: now[0])
  first = reg.start_challenge("owner")
  code = reg.display_code()
  wrong = "000001" if code == "000000" else "000000"
  for _ in range(reg.MAX_ATTEMPTS):
    assert reg.start_challenge("owner") == first
    with pytest.raises(PermissionError):
      reg.confirm_challenge("owner", first, wrong)
  assert reg.display_code() is None
  with pytest.raises(BlockingIOError):
    reg.start_challenge("owner")
  with pytest.raises(BlockingIOError):
    reg.confirm_challenge("owner", first, code)
  now[0] += reg.CHALLENGE_SECONDS
  with pytest.raises(TimeoutError):
    reg.confirm_challenge("owner", first, code)
  second = reg.start_challenge("owner")
  assert second != first and not roots.file.exists()
  assert reg.display_code()
  now[0] += reg.CHALLENGE_SECONDS
  assert reg.display_code() is None


def test_owner_transition_between_request_and_confirmation(roots):
  rid = reg.start_challenge("owner")
  code = reg.display_code()
  config.open_phone_registration()
  assert roots.claim(roots.read_pair()["vehicle"], "a" * 43)
  original = roots.auth_file.read_bytes()
  with pytest.raises(FileExistsError):
    reg.confirm_challenge("owner", rid, code)
  assert roots.auth_file.read_bytes() == original
