import asyncio
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import types

import pytest

from openpilot.selfdrive.carrot.server.services import git_config
from openpilot.selfdrive.carrot.server.services.git_config import prepare_git_pull, repair_git_config


def git(repo, *args, check=True):
  proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, encoding="utf-8", errors="replace")
  if check:
    assert proc.returncode == 0, proc.stdout + proc.stderr
  return proc.stdout.strip() if check else proc


@pytest.fixture(autouse=True)
def isolated_git(monkeypatch):
  monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
  monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
  monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")


def checkout(tmp_path, branch="carrot-wip"):
  seed, remote, device = (tmp_path / name for name in ("seed", "origin.git", "device"))
  seed.mkdir()
  git(seed, "init", "-b", branch)
  git(seed, "config", "user.name", "Git repair test")
  git(seed, "config", "user.email", "test@example.invalid")
  (seed / "version.txt").write_text("old\n")
  git(seed, "add", "version.txt")
  git(seed, "commit", "-qm", "initial")
  git(tmp_path, "clone", "--bare", str(seed), str(remote))
  git(tmp_path, "clone", "--depth=1", "--branch", branch, remote.as_uri(), str(device))
  (seed / "version.txt").write_text("new\n")
  git(seed, "commit", "-qam", "update")
  git(seed, "push", str(remote), branch)
  return seed, remote, device


@pytest.mark.parametrize("branch", ["carrot-wip", "carrot-cinque-terre", "carrot-bmr_v6"])
def test_migrated_fetch_and_upstream_repaired_without_switching_model(tmp_path, branch):
  _, remote, device = checkout(tmp_path, branch)
  old_spec = "+refs/heads/release-tizi-staging:refs/remotes/origin/release-tizi-staging"
  git(device, "config", "--replace-all", "remote.origin.fetch", old_spec)
  git(device, "config", f"branch.{branch}.merge", "refs/heads/release-tizi-staging")
  before = git(device, "rev-parse", "HEAD")
  failed = git(device, "pull", "--ff-only", check=False)
  assert failed.returncode != 0
  assert "couldn't find remote ref refs/heads/release-tizi-staging" in failed.stderr

  rc, output = repair_git_config(str(device))

  assert rc == 0, output
  assert "Removed obsolete fetch ref" in output
  assert f"Upstream repaired: {branch} -> origin/{branch}" in output
  assert git(device, "branch", "--show-current") == branch
  assert git(device, "rev-parse", "HEAD") == before
  assert git(device, "remote", "get-url", "origin") == remote.as_uri()
  git(device, "pull", "--ff-only")
  assert git(device, "rev-parse", "HEAD") == git(remote, "rev-parse", f"refs/heads/{branch}")


def test_removes_duplicate_stale_refs_but_preserves_custom_mappings_and_changes(tmp_path):
  _, _, device = checkout(tmp_path)
  old_spec = "+refs/heads/deleted:refs/remotes/origin/deleted"
  for spec in [old_spec, old_spec, "+refs/tags/*:refs/tags/*", "^refs/heads/private/*"]:
    git(device, "config", "--add", "remote.origin.fetch", spec)
  (device / "version.txt").write_text("local staged change\n")
  git(device, "add", "version.txt")
  (device / "untracked.txt").write_text("keep me\n")
  status = git(device, "status", "--porcelain")
  index = git(device, "write-tree")
  head = git(device, "rev-parse", "HEAD")

  rc, output = repair_git_config(str(device))

  assert rc == 0, output
  specs = git(device, "config", "--get-all", "remote.origin.fetch").splitlines()
  assert old_spec not in specs
  assert "+refs/tags/*:refs/tags/*" in specs
  assert "^refs/heads/private/*" in specs
  assert git(device, "status", "--porcelain") == status
  assert git(device, "write-tree") == index
  assert git(device, "rev-parse", "HEAD") == head


def test_valid_differently_named_upstream_and_non_origin_remote_are_preserved(tmp_path):
  _, _, device = checkout(tmp_path)
  git(device, "remote", "rename", "origin", "my-fork")
  git(device, "branch", "-m", "my-local-branch")
  rc, output = repair_git_config(str(device))
  assert rc == 0, output
  assert git(device, "rev-parse", "--abbrev-ref", "@{upstream}") == "my-fork/carrot-wip"
  assert git(device, "branch", "--show-current") == "my-local-branch"
  before = (device / ".git/config").read_bytes()
  rc, output = repair_git_config(str(device))
  assert rc == 0, output
  assert (device / ".git/config").read_bytes() == before


def test_missing_upstream_reconnected_by_exact_current_branch_name(tmp_path):
  _, _, device = checkout(tmp_path)
  git(device, "branch", "--unset-upstream")
  rc, output = repair_git_config(str(device))
  assert rc == 0, output
  assert git(device, "rev-parse", "--abbrev-ref", "@{upstream}") == "origin/carrot-wip"


def test_missing_remote_branch_does_not_guess_a_model_or_modify_config(tmp_path):
  _, _, device = checkout(tmp_path)
  git(device, "branch", "-m", "carrot-missing-model")
  git(device, "config", "branch.carrot-missing-model.merge", "refs/heads/deleted")
  before = (device / ".git/config").read_bytes()
  rc, output = repair_git_config(str(device))
  assert rc != 0
  assert "No valid upstream or matching remote branch" in output
  assert (device / ".git/config").read_bytes() == before
  assert git(device, "branch", "--show-current") == "carrot-missing-model"


def test_unreachable_remote_preserves_config_and_worktree(tmp_path):
  _, _, device = checkout(tmp_path)
  git(device, "remote", "set-url", "origin", str(tmp_path / "missing.git"))
  before = (device / ".git/config").read_bytes()
  (device / "version.txt").write_text("keep local change\n")
  rc, output = repair_git_config(str(device))
  assert rc != 0
  assert "Git configuration repair failed" in output
  assert (device / ".git/config").read_bytes() == before
  assert (device / "version.txt").read_text() == "keep local change\n"


def test_remote_change_can_repair_fetch_before_user_selects_a_new_branch(tmp_path):
  _, _, device = checkout(tmp_path)
  git(device, "branch", "-m", "release-tizi-staging")
  git(device, "config", "--replace-all", "remote.origin.fetch",
      "+refs/heads/release-tizi-staging:refs/remotes/origin/release-tizi-staging")
  rc, output = repair_git_config(str(device), remote="origin", repair_upstream=False)
  assert rc == 0, output
  assert git(device, "branch", "--show-current") == "release-tizi-staging"
  git(device, "fetch", "origin")
  assert git(device, "rev-parse", "--verify", "refs/remotes/origin/carrot-wip")


def test_detached_head_remains_detached(tmp_path):
  _, _, device = checkout(tmp_path)
  git(device, "checkout", "--detach")
  head = git(device, "rev-parse", "HEAD")
  rc, output = repair_git_config(str(device))
  assert rc == 0, output
  assert git(device, "branch", "--show-current") == ""
  assert git(device, "rev-parse", "HEAD") == head


def test_fetch_failure_does_not_reconnect_upstream(tmp_path, monkeypatch):
  _, _, device = checkout(tmp_path)
  git(device, "config", "branch.carrot-wip.merge", "refs/heads/deleted")
  real_run = git_config.run_git

  def fail_fetch(args, **kwargs):
    if args[0] == "fetch":
      return subprocess.CompletedProcess(["git", *args], 1, "", "fetch failed")
    return real_run(args, **kwargs)

  monkeypatch.setattr(git_config, "run_git", fail_fetch)
  rc, output = repair_git_config(str(device))
  assert rc != 0
  assert "fetch failed" in output
  assert git(device, "config", "branch.carrot-wip.merge") == "refs/heads/deleted"


@pytest.fixture
def web_dispatcher(tmp_path, monkeypatch):
  """Load the real tool dispatcher without starting vehicle-only feature imports."""
  from openpilot.common import repo_update
  monkeypatch.setattr(repo_update, "LOCK_PATH", str(tmp_path / "repo.lock"))
  _, _, device = checkout(tmp_path)
  server_dir = Path(__file__).parents[1]
  base = "openpilot.selfdrive.carrot.server.features"
  for name, directory in [(base, server_dir / "features"), (base + ".tools", server_dir / "features/tools")]:
    package = types.ModuleType(name)
    package.__path__ = [str(directory)]
    monkeypatch.setitem(sys.modules, name, package)
  hardware = types.ModuleType("openpilot.system.hardware")
  hardware.HARDWARE = types.SimpleNamespace(get_device_type=lambda: "tici")
  monkeypatch.setitem(sys.modules, hardware.__name__, hardware)
  loaded = {}
  for name in ("jobs", "actions", "dispatcher"):
    module_name = f"{base}.tools.{name}"
    spec = importlib.util.spec_from_file_location(module_name, server_dir / f"features/tools/{name}.py")
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, module_name, module)
    spec.loader.exec_module(module)
    loaded[name] = module
  dispatcher = loaded["dispatcher"]
  monkeypatch.setattr(dispatcher.jobs, "persist_changed", lambda: None)
  monkeypatch.setattr(dispatcher, "write_git_pull_time", lambda: None)
  monkeypatch.setattr(dispatcher, "clear_recovered_git_ref_error", lambda: None)
  real_run = subprocess.run
  real_run_git = git_config.run_git
  commands = []

  def run(argv, **kwargs):
    if kwargs.get("cwd") == "/data/openpilot":
      kwargs["cwd"] = str(device)
      commands.append(argv)
    return real_run(argv, **kwargs)

  def run_git(args, *, cwd, timeout):
    if cwd == "/data/openpilot":
      cwd = str(device)
      commands.append(["git", *args])
    return real_run_git(args, cwd=cwd, timeout=timeout)

  async def capture(argv, *, cwd, **kwargs):
    result = run(argv, cwd=cwd, timeout=kwargs["timeout"], capture_output=True, text=True)
    return result.returncode, result.stdout + result.stderr

  async def stream(job, argv, *, cwd, **kwargs):
    rc, out = await capture(argv, cwd=cwd, **kwargs)
    dispatcher.jobs.append(job, out)
    return rc

  monkeypatch.setattr(subprocess, "run", run)
  monkeypatch.setattr(git_config, "run_git", run_git)
  monkeypatch.setattr(dispatcher.jobs, "capture_exec", capture)
  monkeypatch.setattr(dispatcher.jobs, "stream_exec", stream)
  return dispatcher, device, commands


@pytest.mark.parametrize('api', ['job', 'sync'])
@pytest.mark.parametrize('action', ['reboot', 'reset_calib', 'rebuild_all'])
def test_web_reboots_use_chime_helper(web_dispatcher, monkeypatch, api, action):
  dispatcher, _, _ = web_dispatcher
  calls = []
  real_popen = subprocess.Popen

  def popen(argv, **kwargs):
    if argv[0] == 'bash':
      calls.append(('command', argv))
      return None
    return real_popen(argv, **kwargs)

  monkeypatch.setattr(dispatcher, 'spawn_reboot', lambda **kw: calls.append(('reboot', kw)))
  monkeypatch.setattr(dispatcher, 'request_full_rebuild', lambda: calls.append(('request', None)))
  monkeypatch.setattr(dispatcher.subprocess, 'Popen', popen)
  monkeypatch.setattr(dispatcher.os, 'remove', lambda path: None)

  async def no_sleep(delay):
    pass

  monkeypatch.setattr(dispatcher.asyncio, 'sleep', no_sleep)
  result = dispatch(dispatcher, api, action)
  assert result['ok']
  delay = {'delay': 1.0} if action in ('reset_calib', 'rebuild_all') and api == 'sync' else {}
  # Rebuild All never runs SCons from the web server; it leaves a request for
  # the launcher and reboots.
  assert calls == ([('request', None)] if action == 'rebuild_all' else []) + [('reboot', delay)]


@pytest.mark.parametrize('api', ['job', 'sync'])
def test_rebuild_all_does_not_reboot_without_request(web_dispatcher, monkeypatch, api):
  dispatcher, _, _ = web_dispatcher
  calls = []

  def fail():
    raise OSError('read-only file system')

  monkeypatch.setattr(dispatcher, 'spawn_reboot', lambda **kw: calls.append(('reboot', kw)))
  monkeypatch.setattr(dispatcher, 'request_full_rebuild', fail)
  result = dispatch(dispatcher, api, 'rebuild_all')
  assert not result['ok'] and 'read-only file system' in result['error']
  assert calls == []


def dispatch(dispatcher, api, action, **payload):
  if api == "job":
    job = {"id": "git-repair-test", "action": action, "payload": payload}
    asyncio.run(dispatcher.run_tool_job(job))
    return job["result"]
  response = asyncio.run(dispatcher.dispatch_sync(None, {"action": action, **payload}))
  return json.loads(response.text)


@pytest.mark.parametrize("api", ["job", "sync"])
def test_manual_pull_recovers_orphaned_index_lock(web_dispatcher, api, monkeypatch):
  from openpilot.common import repo_update
  dispatcher, device, _ = web_dispatcher
  lock = device / ".git/index.lock"
  lock.write_bytes(b"interrupted Git operation")
  monkeypatch.setattr(repo_update, "STALE_INDEX_SECONDS", -1)
  monkeypatch.setattr(repo_update, "git_process_running", lambda: False)
  result = dispatch(dispatcher, api, "git_pull")
  assert result["ok"], result
  assert not lock.exists()


@pytest.mark.parametrize("api", ["job", "sync"])
def test_manual_git_waits_while_build_owns_checkout(web_dispatcher, api):
  from openpilot.common.repo_update import repo_lock
  dispatcher, _, commands = web_dispatcher
  with repo_lock():
    result = dispatch(dispatcher, api, "git_pull")
  assert not result["ok"]
  assert result["error_code"] == "GIT_BUSY"
  assert commands == []


@pytest.mark.parametrize("api", ["job", "sync"])
@pytest.mark.parametrize("mode", ["hard", "mixed", "soft"])
def test_web_reset_repairs_migration_before_requested_reset(web_dispatcher, api, mode):
  dispatcher, device, commands = web_dispatcher
  git(device, "config", "--replace-all", "remote.origin.fetch",
      "+refs/heads/release-tizi-staging:refs/remotes/origin/release-tizi-staging")
  git(device, "config", "branch.carrot-wip.merge", "refs/heads/release-tizi-staging")
  (device / "version.txt").write_text("user change\n")

  result = dispatch(dispatcher, api, "git_reset", mode=mode, target="HEAD")

  assert result["ok"], result
  assert git(device, "rev-parse", "--abbrev-ref", "@{upstream}") == "origin/carrot-wip"
  fetch = ["git", "fetch", "--prune", "--no-recurse-submodules", "origin", "+refs/heads/carrot-wip:refs/remotes/origin/carrot-wip"]
  assert commands.index(fetch) < commands.index(["git", "reset", f"--{mode}", "HEAD"])
  assert (device / "version.txt").read_text() == ("old\n" if mode == "hard" else "user change\n")


@pytest.mark.parametrize("api", ["job", "sync"])
def test_web_pull_repairs_config_and_updates_current_branch(web_dispatcher, api):
  dispatcher, device, _ = web_dispatcher
  git(device, "config", "--replace-all", "remote.origin.fetch",
      "+refs/heads/release-tizi-staging:refs/remotes/origin/release-tizi-staging")
  result = dispatch(dispatcher, api, "git_pull")
  assert result["ok"], result
  assert (device / "version.txt").read_text() == "new\n"
  assert git(device, "branch", "--show-current") == "carrot-wip"


@pytest.mark.parametrize("api", ["job", "sync"])
@pytest.mark.parametrize("action", ["git_reset", "git_pull"])
def test_web_repair_failure_does_not_reset_or_pull(web_dispatcher, api, action):
  dispatcher, device, commands = web_dispatcher
  git(device, "remote", "set-url", "origin", str(device / "missing.git"))
  (device / "version.txt").write_text("keep my changes\n")
  result = dispatch(dispatcher, api, action, mode="hard", target="HEAD")
  assert not result["ok"], result
  assert not any(cmd[:2] in (["git", "reset"], ["git", "pull"]) for cmd in commands)
  assert (device / "version.txt").read_text() == "keep my changes\n"


@pytest.mark.parametrize("api", ["job", "sync"])
@pytest.mark.parametrize("action", ["git_remote_set", "git_remote_add"])
def test_web_remote_change_removes_inherited_fetch_ref(web_dispatcher, api, action):
  dispatcher, device, _ = web_dispatcher
  url = git(device, "remote", "get-url", "origin")
  git(device, "config", "--replace-all", "remote.origin.fetch",
      "+refs/heads/release-tizi-staging:refs/remotes/origin/release-tizi-staging")
  result = dispatch(dispatcher, api, action, name="origin", url=url)
  assert result["ok"], result
  git(device, "fetch", "origin")


def add_other_model(device):
  seed = device.parent / "seed"
  remote = device.parent / "origin.git"
  git(seed, "checkout", "-b", "carrot-other", "HEAD~1")
  (seed / "other-model.txt").write_text("other model only\n")
  git(seed, "add", "other-model.txt")
  git(seed, "commit", "-qm", "other model")
  git(seed, "push", str(remote), "carrot-other")
  git(device, "config", "--replace-all", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*")
  return git(seed, "rev-parse", "carrot-wip")


@pytest.mark.parametrize("api", ["job", "sync"])
@pytest.mark.parametrize("duplicate_tracking", [False, True])
def test_pull_applies_only_selected_model_despite_multiple_fetch_heads(web_dispatcher, monkeypatch, api, duplicate_tracking):
  dispatcher, device, commands = web_dispatcher
  expected = add_other_model(device)
  if duplicate_tracking:
    git(device, "config", "--add", "branch.carrot-wip.merge", "refs/heads/carrot-other")
    failed = git(device, "pull", "--ff-only", check=False)
    assert failed.returncode != 0
    assert "Cannot fast-forward to multiple branches" in failed.stderr

  def prepare(repo):
    result = prepare_git_pull(repo)
    # Reproduce an unrelated fetch changing FETCH_HEAD after target selection.
    git(device, "fetch", "origin", "carrot-wip", "carrot-other")
    assert len((device / ".git/FETCH_HEAD").read_text().splitlines()) == 2
    return result

  monkeypatch.setattr(dispatcher, "prepare_git_pull", prepare)
  result = dispatch(dispatcher, api, "git_pull")
  assert result["ok"], result
  assert git(device, "rev-parse", "HEAD") == expected
  assert git(device, "branch", "--show-current") == "carrot-wip"
  assert git(device, "config", "--get-all", "branch.carrot-wip.merge") == "refs/heads/carrot-wip"
  assert not (device / "other-model.txt").exists()
  assert ["git", "merge", "--ff-only", expected] in commands


def test_ambiguous_tracking_without_exact_branch_does_not_guess_model(tmp_path):
  _, _, device = checkout(tmp_path)
  add_other_model(device)
  git(device, "branch", "-m", "unknown-model")
  git(device, "config", "--add", "branch.unknown-model.merge", "refs/heads/carrot-other")
  config = (device / ".git/config").read_bytes()
  before = git(device, "rev-parse", "HEAD")
  rc, output, target = prepare_git_pull(str(device))
  assert rc != 0 and not target, output
  assert (device / ".git/config").read_bytes() == config
  assert git(device, "rev-parse", "HEAD") == before


def test_auto_update_repairs_tracking_and_ignores_unrelated_fetch(web_dispatcher, monkeypatch):
  from openpilot.selfdrive.carrot.server.services import auto_update, git_status

  _, device, commands = web_dispatcher
  expected = add_other_model(device)
  git(device, "config", "--add", "branch.carrot-wip.merge", "refs/heads/carrot-other")
  events = []

  async def run_git(args, timeout=10):  # noqa: ASYNC109 -- matches the production Git adapter
    proc = await asyncio.to_thread(subprocess.run, ["git", *args], cwd="/data/openpilot", capture_output=True, text=True, timeout=timeout)
    return proc.returncode, (proc.stdout + proc.stderr).strip()

  async def notify(head):
    pass

  def prepare(repo):
    result = prepare_git_pull(repo)
    git(device, "fetch", "origin", "carrot-wip", "carrot-other")
    return result

  monkeypatch.setattr(git_status, "_git", run_git)
  monkeypatch.setattr(auto_update, "_git", run_git)
  monkeypatch.setattr(auto_update, "get_git_status", git_status._read_status)
  monkeypatch.setattr(auto_update, "prepare_git_pull", prepare)
  monkeypatch.setattr(auto_update, "read_auto_update_state", dict)
  monkeypatch.setattr(auto_update, "write_auto_update_event", lambda status, **fields: events.append(status) or {"status": status})
  monkeypatch.setattr(auto_update, "_set_auto_update_alert", lambda *args: None)
  monkeypatch.setattr(auto_update, "write_git_pull_time", lambda: None)
  monkeypatch.setattr(auto_update, "_notify_cwp", notify)
  monkeypatch.setattr(auto_update, "_last_pull_at", float("-inf"))
  assert asyncio.run(auto_update._attempt_update(types.SimpleNamespace(ready=lambda: True))) == (True, True, expected)
  assert events == ["pulling", "updated"]
  assert git(device, "rev-parse", "HEAD") == expected
  assert not (device / "other-model.txt").exists()
  assert ["git", "merge", "--ff-only", expected] in commands


def test_recovery_pull_uses_same_selected_branch_repair(tmp_path, monkeypatch):
  from openpilot.selfdrive.carrot.server.services import git_config
  _, _, device = checkout(tmp_path)
  expected = add_other_model(device)
  git(device, "config", "--add", "branch.carrot-wip.merge", "refs/heads/carrot-other")
  monkeypatch.chdir(device)
  assert git_config.main() == 0
  assert git(device, "rev-parse", "HEAD") == expected
  assert not (device / "other-model.txt").exists()


def test_duplicate_tracking_preserves_valid_renamed_branch_and_remote(tmp_path):
  _, _, device = checkout(tmp_path)
  git(device, "branch", "-m", "my-local-branch")
  git(device, "remote", "rename", "origin", "my-fork")
  git(device, "config", "--add", "branch.my-local-branch.merge", "refs/heads/carrot-wip")
  rc, output, target = prepare_git_pull(str(device))
  assert rc == 0, output
  assert target == git(device, "rev-parse", "refs/remotes/my-fork/carrot-wip")
  assert git(device, "config", "--get-all", "branch.my-local-branch.merge") == "refs/heads/carrot-wip"
  assert git(device, "branch", "--show-current") == "my-local-branch"


def test_duplicate_tracking_is_not_repaired_before_successful_fetch(tmp_path, monkeypatch):
  _, _, device = checkout(tmp_path)
  add_other_model(device)
  git(device, "config", "--add", "branch.carrot-wip.merge", "refs/heads/carrot-other")
  before = (device / ".git/config").read_bytes()
  original = git_config.run_git

  def fail_fetch(args, **kwargs):
    if args[0] == "fetch":
      return subprocess.CompletedProcess(["git", *args], 1, "", "offline")
    return original(args, **kwargs)

  monkeypatch.setattr(git_config, "run_git", fail_fetch)
  rc, output, target = prepare_git_pull(str(device))
  assert rc != 0 and not target, output
  assert (device / ".git/config").read_bytes() == before


@pytest.mark.parametrize("api", ["job", "sync"])
def test_pull_refuses_divergence_without_merging_other_history(web_dispatcher, api):
  dispatcher, device, _ = web_dispatcher
  git(device, "config", "user.name", "Local change")
  git(device, "config", "user.email", "test@example.invalid")
  (device / "local.txt").write_text("local commit\n")
  git(device, "add", "local.txt")
  git(device, "commit", "-qm", "local commit")
  before = git(device, "rev-parse", "HEAD")
  result = dispatch(dispatcher, api, "git_pull")
  assert not result["ok"], result
  assert git(device, "rev-parse", "HEAD") == before


@pytest.mark.parametrize("api", ["job", "sync"])
@pytest.mark.parametrize("wildcard", [False, True])
def test_shallow_picker_lists_heads_and_fetches_only_selected_branch(web_dispatcher, api, wildcard, monkeypatch):
  fetch_timeouts = []
  run = git_config.run_git

  def timed(args, *, cwd, timeout):
    if 'fetch' in args:
      fetch_timeouts.append(timeout)
    return run(args, cwd=cwd, timeout=timeout)

  monkeypatch.setattr(git_config, "run_git", timed)
  dispatcher, device, commands = web_dispatcher
  seed = device.parent / "seed"
  remote = device.parent / "origin.git"
  selected = "models/second"
  other = "models/other"
  for branch in (selected, other):
    git(seed, "switch", "-c", branch, "carrot-wip")
    (seed / "version.txt").write_text(branch)
    git(seed, "commit", "-qam", branch)
    git(seed, "push", str(remote), branch)
  # A tag with the same name as the selected branch must not be downloaded.
  git(seed, "tag", selected, other)
  git(seed, "push", str(remote), f"refs/tags/{selected}")
  git(device, "remote", "add", "fork", remote.as_uri())
  if wildcard:
    git(device, "remote", "set-branches", "origin", "*")

  def missing(branch):
    oid = git(seed, "rev-parse", f"refs/heads/{branch}")
    return git(device, "cat-file", "-e", oid, check=False).returncode != 0

  assert git(device, "rev-parse", "--is-shallow-repository") == "true"
  git_dir = device / ".git"
  config_before = (git_dir / "config").read_bytes()
  shallow_before = (git_dir / "shallow").read_bytes()
  refs_before = git(device, "show-ref")
  objects_before = git(device, "count-objects", "-v")
  lock = git_dir / "index.lock"
  lock.write_bytes(b"existing index lock")
  listed = dispatch(dispatcher, api, "git_branch_list")
  assert listed["ok"], listed
  assert listed["current_branch"] == "carrot-wip"
  assert sorted(listed["branches"]) == sorted([
    "carrot-wip", "origin/carrot-wip", "fork/carrot-wip",
    f"origin/{selected}", f"origin/{other}", f"fork/{selected}", f"fork/{other}",
  ])
  assert listed["remote_urls"] == dict.fromkeys(("origin", "fork"), remote.as_uri())
  assert (git_dir / "config").read_bytes() == config_before
  assert (git_dir / "shallow").read_bytes() == shallow_before
  assert git(device, "show-ref") == refs_before
  assert git(device, "count-objects", "-v") == objects_before
  assert missing(selected) and missing(other) and missing("carrot-wip")
  assert lock.read_bytes() == b"existing index lock"
  assert all(argv[1] in ("rev-parse", "for-each-ref", "remote", "ls-remote", "branch") for argv in commands)
  lock.unlink()

  git(seed, "switch", selected)
  (seed / "version.txt").write_text("selected updated since listing")
  git(seed, "commit", "-qam", "update selected")
  git(seed, "push", str(remote), f"refs/heads/{selected}")
  choice = next(item for item in listed["branch_items"] if item["ref"] == f"origin/{selected}")
  switched = dispatch(dispatcher, api, "git_checkout", branch=choice["ref"], **{
    key: choice[key] for key in ("kind", "remote", "name")
  })
  assert switched["ok"], switched
  assert git(device, "branch", "--show-current") == selected
  assert git(device, "rev-parse", "HEAD") == git(seed, "rev-parse", f"refs/heads/{selected}")
  assert git(device, "rev-parse", "--abbrev-ref", "@{upstream}") == f"origin/{selected}"
  assert git(device, "config", "branch.carrot-wip.remote") == "origin"
  assert git(device, "config", "branch.carrot-wip.merge") == "refs/heads/carrot-wip"
  assert (git_dir / "shallow").read_bytes() == shallow_before
  assert missing(other)
  assert git(device, "for-each-ref", "--format=%(refname)", "refs/tags") == ""
  assert fetch_timeouts == [900]
  assert [argv for argv in commands if "fetch" in argv] == [
    ["git", "-c", "http.lowSpeedLimit=1000", "-c", "http.lowSpeedTime=120", "fetch",
     "--no-tags", "--no-recurse-submodules", "--refmap=", "--", "origin", f"+refs/heads/{selected}:refs/remotes/origin/{selected}"]
  ]

  config_selected = (git_dir / "config").read_bytes()
  local = dispatch(dispatcher, api, "git_checkout", kind="local", branch="carrot-wip", name="carrot-wip")
  assert local["ok"], local
  assert git(device, "branch", "--show-current") == "carrot-wip"
  assert git(device, "rev-parse", "--abbrev-ref", "@{upstream}") == "origin/carrot-wip"
  assert (git_dir / "config").read_bytes() == config_selected
  assert missing(other)


@pytest.mark.parametrize("api", ["job", "sync", "automatic"])
def test_pull_preempts_status_without_restarting_queued_fetch(web_dispatcher, monkeypatch, api):
  from openpilot.selfdrive.carrot.server.services import auto_update, git_status

  dispatcher, device, _ = web_dispatcher
  monkeypatch.setattr(git_status, "_lock", None)
  original = {"available": True, "state": "ok", "behind": 1, "target_head": "new",
              "head": "old", "branch": "carrot-wip", "checked_at": git_status._now()}
  monkeypatch.setattr(git_status, "_cache", original)
  monkeypatch.setattr(auto_update, "_last_pull_at", float("-inf"))
  calls = []

  async def read():
    calls.append("reading")
    started.set()
    try:
      await asyncio.Event().wait()
    finally:
      await asyncio.sleep(0)
      calls.append("cleaned")

  async def git_info(args, timeout):
    return 0, "old" if args[0] == "rev-parse" else "carrot-wip"

  async def pull(head):
    calls.append("pull")
    return True, True, head

  async def prepare(repo):
    assert calls == ["reading", "cleaned"]
    calls.append("prepare")

  monkeypatch.setattr(git_status, "_read_status", read)
  monkeypatch.setattr(auto_update, "_git", git_info)
  monkeypatch.setattr(auto_update, "prepare_repo", prepare)
  monkeypatch.setattr(dispatcher, "prepare_repo", prepare)
  monkeypatch.setattr(auto_update, "prepare_git_pull", lambda repo: (0, "", "new"))
  monkeypatch.setattr(auto_update, "_run_git_pull", pull)

  async def scenario():
    nonlocal started
    started = asyncio.Event()
    active = asyncio.create_task(git_status.get_git_status(force=True))
    await started.wait()
    queued = asyncio.create_task(git_status.get_git_status(force=True))
    await asyncio.sleep(0)
    if api == "automatic":
      assert await auto_update._attempt_update(types.SimpleNamespace(ready=lambda: True)) == (True, True, "new")
      assert calls[-1] == "pull"
    else:
      old = git(device, "rev-parse", "HEAD")
      if api == "job":
        job = {"id": "priority-test", "action": "git_pull", "payload": {}}
        await dispatcher.run_tool_job(job)
        assert job["result"]["ok"]
      else:
        response = await dispatcher.dispatch_sync(None, {"action": "git_pull"})
        assert json.loads(response.text)["ok"]
      assert git(device, "rev-parse", "HEAD") != old
    assert (await active)["state"] == (await queued)["state"] == "busy"
    assert git_status._cache is None

  started = None
  asyncio.run(asyncio.wait_for(scenario(), 10))


def test_status_cleanup_preserves_caller_cancellation_and_cache(tmp_path, monkeypatch):
  from openpilot.common import repo_update
  from openpilot.selfdrive.carrot.server.services import git_status

  monkeypatch.setattr(repo_update, "LOCK_PATH", str(tmp_path / "priority.lock"))
  monkeypatch.setattr(git_status, "_lock", None)
  previous = {"state": "ok", "checked_at": git_status._now()}
  monkeypatch.setattr(git_status, "_cache", previous)

  async def scenario():
    started = asyncio.Event()

    async def read():
      started.set()
      await asyncio.Event().wait()

    monkeypatch.setattr(git_status, "_read_status", read)
    task = asyncio.create_task(git_status.get_git_status(force=True))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
      await task
    assert await git_status.get_git_status() == previous
    with repo_update.repo_lock():
      assert (await git_status.get_git_status(force=True))["state"] == "busy"
    assert git_status._active_read is None and git_status._waiting_writers == 0

  asyncio.run(scenario())


@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups and flock inheritance")
def test_status_preemption_reaps_child_before_writer_enters(tmp_path, monkeypatch):
  from openpilot.common import repo_update
  from openpilot.selfdrive.carrot.server.services import git_status

  monkeypatch.setattr(repo_update, "LOCK_PATH", str(tmp_path / "priority.lock"))
  monkeypatch.setattr(git_status, "_lock", None)
  monkeypatch.setattr(git_status, "_cache", None)
  create = asyncio.create_subprocess_exec

  async def scenario():
    children = []
    started = asyncio.Event()

    async def spawn(*args, **kwargs):
      proc = await create(sys.executable, "-c", "import time; time.sleep(60)", **kwargs)
      children.append(proc)
      started.set()
      return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(git_status, "REPO_DIR", str(tmp_path))
    task = asyncio.create_task(git_status.get_git_status(force=True))
    await started.wait()
    await git_status.yield_status_to_update()
    with repo_update.repo_lock():
      assert len(children) == 1 and children[0].returncode is not None
    assert (await task)["state"] == "busy"
    assert git_status._cache is None

  asyncio.run(asyncio.wait_for(scenario(), 5))


@pytest.mark.parametrize("migrated", [False, True])
def test_shallow_sync_repairs_upstream_without_fetching_foreign_branch(tmp_path, migrated):
  from openpilot.selfdrive.carrot.server.services.git_config import sync_shallow_refs

  seed, remote, device = checkout(tmp_path)
  git(seed, "switch", "-c", "foreign")
  git(seed, "commit", "--allow-empty", "-qm", "unrelated branch")
  foreign_head = git(seed, "rev-parse", "HEAD")
  git(seed, "push", str(remote), "foreign")
  wildcard = "+refs/heads/*:refs/remotes/origin/*"
  stale = "+refs/heads/stale:refs/remotes/origin/stale"
  git(device, "config", "--replace-all", "remote.origin.fetch", stale if migrated else wildcard)
  if migrated:
    git(device, "config", "branch.carrot-wip.merge", "refs/heads/stale")
  head = git(device, "rev-parse", "HEAD")

  rc, output = sync_shallow_refs(str(device))

  assert rc == 0, output
  assert git(device, "rev-parse", "HEAD") == head
  assert git(device, "rev-parse", "--abbrev-ref", "@{upstream}") == "origin/carrot-wip"
  assert git(device, "rev-parse", "@{upstream}") == git(remote, "rev-parse", "refs/heads/carrot-wip")
  assert git(device, "show-ref", "--verify", "refs/remotes/origin/foreign", check=False).returncode != 0
  assert git(device, "cat-file", "-e", foreign_head, check=False).returncode != 0
  expected = "+refs/heads/carrot-wip:refs/remotes/origin/carrot-wip" if migrated else wildcard
  assert git(device, "config", "--get-all", "remote.origin.fetch") == expected


def test_shallow_sync_preserves_negative_refspec(tmp_path):
  from openpilot.selfdrive.carrot.server.services.git_config import sync_shallow_refs

  _, _, device = checkout(tmp_path)
  excluded = "^refs/heads/carrot-*"
  git(device, "config", "--add", "remote.origin.fetch", excluded)
  before = git(device, "rev-parse", "refs/remotes/origin/carrot-wip")
  rc, output = sync_shallow_refs(str(device))
  assert rc != 0 and "excluded" in output
  assert git(device, "rev-parse", "refs/remotes/origin/carrot-wip") == before
  assert excluded in git(device, "config", "--get-all", "remote.origin.fetch").splitlines()


def test_shallow_sync_leaves_full_clone_to_existing_fetch(tmp_path):
  from openpilot.selfdrive.carrot.server.services.git_config import sync_shallow_refs

  _, remote, _ = checkout(tmp_path)
  full = tmp_path / "full"
  git(tmp_path, "clone", remote.as_uri(), str(full))
  assert sync_shallow_refs(str(full)) is None


@pytest.mark.parametrize("api", ["job", "sync"])
@pytest.mark.parametrize("excluded", [False, True])
def test_web_shallow_sync_does_not_use_broad_fetch(web_dispatcher, api, excluded):
  dispatcher, device, commands = web_dispatcher
  seed = device.parent / "seed"
  origin = device.parent / "origin.git"
  other_remote = device.parent / "unrelated.git"
  selected = add_other_model(device)
  foreign = git(seed, "rev-parse", "carrot-other")
  git(seed, "tag", "only-on-origin", "carrot-wip")
  git(seed, "push", str(origin), "refs/tags/only-on-origin")
  git(seed, "switch", "-c", "only-on-unrelated", "carrot-wip")
  git(seed, "commit", "--allow-empty", "-qm", "unrelated remote commit")
  unrelated = git(seed, "rev-parse", "HEAD")
  git(device.parent, "init", "--bare", str(other_remote))
  git(seed, "push", str(other_remote), "only-on-unrelated")
  git(device, "remote", "add", "unrelated", other_remote.as_uri())
  if excluded:
    git(device, "config", "--add", "remote.origin.fetch", "^refs/heads/carrot-wip")
  head = git(device, "rev-parse", "HEAD")
  tracked = git(device, "rev-parse", "refs/remotes/origin/carrot-wip")
  refs_before = set(git(device, "for-each-ref", "--format=%(refname)", "refs/remotes", "refs/tags").splitlines())
  assert {"refs/remotes/origin/carrot-wip"} <= refs_before <= {"refs/remotes/origin/carrot-wip", "refs/remotes/origin/HEAD"}

  result = dispatch(dispatcher, api, "git_sync")

  assert result["ok"] is not excluded, result
  assert git(device, "rev-parse", "HEAD") == head
  assert git(device, "rev-parse", "refs/remotes/origin/carrot-wip") == (tracked if excluded else selected)
  assert set(git(device, "for-each-ref", "--format=%(refname)", "refs/remotes", "refs/tags").splitlines()) == refs_before
  assert all(git(device, "cat-file", "-e", oid, check=False).returncode != 0 for oid in (foreign, unrelated))
  fetches = [argv for argv in commands if argv[:2] == ["git", "fetch"]]
  if excluded:
    assert "excluded" in str(result)
    assert not fetches
  else:
    assert len(fetches) == 1
    assert "--no-tags" in fetches[0] and "--refmap=" in fetches[0]
    assert fetches[0][-2:] == ["origin", "+refs/heads/carrot-wip:refs/remotes/origin/carrot-wip"]


@pytest.mark.parametrize("local_upstream", [False, True])
def test_shallow_sync_requires_remote_but_general_repair_accepts_local_config(tmp_path, local_upstream):
  from openpilot.selfdrive.carrot.server.services.git_config import sync_shallow_refs

  _, _, device = checkout(tmp_path)
  git(device, "remote", "remove", "origin")
  if local_upstream:
    git(device, "config", "branch.carrot-wip.remote", ".")
    git(device, "config", "branch.carrot-wip.merge", "refs/heads/carrot-wip")
  config = (device / ".git/config").read_bytes()
  head = git(device, "rev-parse", "HEAD")

  rc, output = sync_shallow_refs(str(device))
  assert rc != 0, output
  expected = "current upstream is local" if local_upstream else "none is configured"
  assert expected in output
  assert repair_git_config(str(device))[0] == 0
  assert (device / ".git/config").read_bytes() == config
  assert git(device, "rev-parse", "HEAD") == head


@pytest.mark.parametrize("scenario", ["diverged", "timeout", "fast_forward", "other_car"])
def test_pv5_manual_pull_checks_history_before_reset(web_dispatcher, monkeypatch, scenario):
  dispatcher, device, commands = web_dispatcher
  monkeypatch.setattr(dispatcher, "_pv5_manual_pull", lambda: scenario != "other_car", raising=False)
  if scenario in ("diverged", "other_car"):
    git(device, "-c", "user.name=Local", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-qm", "local")
  if scenario == "timeout":
    capture = dispatcher.jobs.capture_exec

    async def slow_check(command, **kwargs):
      if command[1] == "merge-base":
        return 124, "timeout"
      return await capture(command, **kwargs)

    monkeypatch.setattr(dispatcher.jobs, "capture_exec", slow_check)
  head = git(device, "rev-parse", "HEAD")
  version = device / "version.txt"
  version.write_text("staged\n")
  git(device, "add", "version.txt")
  index = git(device, "write-tree")
  version.write_text("unstaged\n")
  result = dispatch(dispatcher, "job", "git_pull")
  reset = ["git", "reset", "--hard"] in commands
  if scenario == "fast_forward":
    assert result["ok"] and reset and version.read_text() == "new\n"
  elif scenario == "other_car":
    assert not result["ok"] and reset and version.read_text() == "old\n"
  else:
    assert not result["ok"] and not reset
    assert git(device, "rev-parse", "HEAD") == head
    assert git(device, "write-tree") == index and version.read_text() == "unstaged\n"
