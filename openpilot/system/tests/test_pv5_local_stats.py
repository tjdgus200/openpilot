import os

import pytest


@pytest.mark.parametrize(("pv5", "connect", "rotates"), [
  (True, False, True), (False, False, False), (True, True, False),
])
def test_full_stats_queue_rotates_only_for_offline_pv5(tmp_path, monkeypatch, pv5, connect, rotates):
  from openpilot.selfdrive.carrot.server.services import settings
  from openpilot.system import statsd

  monkeypatch.setattr(settings, "current_is_pv5_on_c3", lambda: pv5)
  if connect:
    monkeypatch.setenv("COMMA_CONNECT_ENABLED", "1")
  else:
    monkeypatch.delenv("COMMA_CONNECT_ENABLED", raising=False)
  monkeypatch.setattr(statsd, "STATS_DIR_FILE_LIMIT", 200)
  for index in range(199):
    path = tmp_path / f"abcdef01_{198 - index}"
    path.touch()
    os.utime(path, (1000 + index, 1000 + index))

  assert statsd._make_stats_space(str(tmp_path))
  assert len(list(tmp_path.iterdir())) == 199
  (tmp_path / "12345678_0").touch()
  assert statsd._make_stats_space(str(tmp_path)) is rotates
  if rotates:
    assert {p.name for p in tmp_path.iterdir()} == {"12345678_0"} | {f"abcdef01_{i}" for i in range(197)}
  else:
    assert len(list(tmp_path.iterdir())) == 200


def test_offline_pv5_stats_keep_unrelated_and_linked_entries(tmp_path, monkeypatch):
  from openpilot.selfdrive.carrot.server.services import settings
  from openpilot.system import statsd

  monkeypatch.setattr(settings, "current_is_pv5_on_c3", lambda: True)
  monkeypatch.delenv("COMMA_CONNECT_ENABLED", raising=False)
  root = tmp_path / "stats"
  root.mkdir()
  unrelated = root / "other"
  unrelated.touch()
  (root / "abcdef01_0").hardlink_to(unrelated)
  (root / "abcdef01_1").symlink_to(unrelated)
  (root / "abcdef01_2").mkdir()
  (root / "abcdef01_3.tmp").touch()
  protected = set(root.iterdir())
  monkeypatch.setattr(statsd, "STATS_DIR_FILE_LIMIT", len(protected))
  assert not statsd._make_stats_space(str(root))
  assert set(root.iterdir()) == protected

  candidate = root / "abcdef01_4"
  candidate.touch()
  alias = tmp_path / "alias"
  alias.symlink_to(root, target_is_directory=True)
  assert not statsd._make_stats_space(f"{alias}/")
  assert set(root.iterdir()) == protected | {candidate}
