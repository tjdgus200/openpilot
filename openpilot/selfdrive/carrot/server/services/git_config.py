"""Repair migrated checkout configuration without changing the selected model."""
from __future__ import annotations

import subprocess

from openpilot.common.repo_update import child_lock_kwargs


class GitConfigError(Exception):
  pass


def repair_git_config(repo_dir: str, *, remote: str | None = None, repair_upstream: bool = True, shallow_sync: bool = False) -> tuple[int, str]:
  """Verify remote heads, remove obsolete fetch refs, and reconnect missing upstreams.

  A valid differently named upstream is intentional and is preserved. A missing
  upstream may only fall back to the current branch's exact name on the selected
  remote. Never select a different model branch or replace a remote URL here.
  """
  messages: list[str] = []

  def git(*args: str, allowed: tuple[int, ...] = (0,), timeout: float = 15.0) -> str:
    proc = subprocess.run(
      ["git", *args], cwd=repo_dir, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, **child_lock_kwargs(),
    )
    output = "\n".join(part.strip() for part in (proc.stdout, proc.stderr) if part.strip())
    if proc.returncode not in allowed:
      raise GitConfigError(output or f"git {args[0]} failed ({proc.returncode})")
    return output

  try:
    branch = git("symbolic-ref", "--quiet", "--short", "HEAD", allowed=(0, 1))
    configured_remote = git("config", "--get", f"branch.{branch}.remote", allowed=(0, 1)) if branch else ""
    remotes = git("remote").splitlines()
    selected_remote = remote or configured_remote or ("origin" if "origin" in remotes else "")
    if selected_remote == ".":
      if shallow_sync:
        raise GitConfigError("Shallow sync requires a remote upstream; the current upstream is local.")
      return 0, "Git configuration: local upstream preserved."
    if not selected_remote and not remotes:
      if shallow_sync:
        raise GitConfigError("Shallow sync requires a remote; none is configured.")
      return 0, "Git configuration: no remote configured."
    if selected_remote not in remotes:
      raise GitConfigError("Current Git remote is missing; select the intended repository before retrying.")

    messages.append(f"Checking Git configuration for {selected_remote}.")
    # Inspect the server, not potentially stale refs/remotes left in the checkout.
    advertised = git("ls-remote", "--heads", "--", selected_remote, timeout=30.0)
    heads = {}
    for line in advertised.splitlines():
      parts = line.split()
      if len(parts) == 2 and parts[1].startswith("refs/heads/"):
        heads[parts[1][len("refs/heads/"):]] = parts[0]

    target = ""
    merge_refs = git("config", "--get-all", f"branch.{branch}.merge", allowed=(0, 1)).splitlines() if branch else []
    if repair_upstream and branch:
      if len(merge_refs) > 1:
        # A vehicle selects one branch. Recover duplicate/stale merge entries
        # using that exact branch, never by choosing an arbitrary model.
        if len(set(merge_refs)) > 1 and branch not in heads:
          raise GitConfigError("Multiple upstream branches configured and no matching remote branch exists.")
        local = git("config", "--local", "--get-all", f"branch.{branch}.merge", allowed=(0, 1)).splitlines()
        if merge_refs != local:
          raise GitConfigError("Multiple upstream branches are inherited from outside this checkout; correct their source config.")
        if len(set(merge_refs)) > 1:
          target = branch
      merge_ref = merge_refs[0] if merge_refs else ""
      tracked_branch = merge_ref[len("refs/heads/"):] if merge_ref.startswith("refs/heads/") else ""
      if not target and configured_remote == selected_remote and tracked_branch in heads:
        target = tracked_branch
      elif not target and branch in heads:
        target = branch
      elif not target:
        raise GitConfigError(f"No valid upstream or matching remote branch for {branch}; select the intended branch before retrying.")

    if shallow_sync and not target:
      raise GitConfigError("Shallow sync needs a checked-out branch with a remote counterpart.")

    key = f"remote.{selected_remote}.fetch"
    specs = git("config", "--get-all", key, allowed=(0, 1)).splitlines()
    local_specs = git("config", "--local", "--get-all", key, allowed=(0, 1)).splitlines()
    obsolete = []
    for spec in specs:
      source = spec.removeprefix("+").split(":", 1)[0]
      if source.startswith("refs/heads/") and "*" not in source and source[len("refs/heads/"):] not in heads:
        if spec not in local_specs:
          raise GitConfigError(f"Obsolete fetch ref {source} is inherited from outside this checkout; its source config must be corrected.")
        obsolete.append(spec)

    fetch_refs = [f"+refs/heads/{target}:refs/remotes/{selected_remote}/{target}"] if target else []
    if shallow_sync:
      source = f"refs/heads/{target}"
      tracking = f"refs/remotes/{selected_remote}/{target}"
      mapped = _has_tracking_mapping(specs, source, tracking, selected_remote)
      output = git("fetch", "--no-tags", "--no-recurse-submodules", "--refmap=", "--",
                   selected_remote, *fetch_refs, timeout=180.0)
      if git("rev-parse", "--verify", tracking) != heads[target]:
        raise GitConfigError(f"Remote branch {selected_remote}/{target} changed during sync; retry.")
    for spec in dict.fromkeys(obsolete):
      git("config", "--local", "--fixed-value", "--unset-all", key, spec)
      messages.append(f"Removed obsolete fetch ref: {spec}")
    if shallow_sync:
      if not mapped:
        git("config", "--local", "--add", key, fetch_refs[0])
    else:
      wildcard = f"+refs/heads/*:refs/remotes/{selected_remote}/*"
      if wildcard not in specs:
        # Keep tag mappings, negative refspecs, and other deliberate mappings.
        git("config", "--local", "--add", key, wildcard)
        messages.append(f"Enabled remote branch tracking for {selected_remote}.")
      output = git("fetch", "--prune", "--no-recurse-submodules", selected_remote, *fetch_refs, timeout=180.0)
    if output:
      messages.append(output)
    if target:
      upstream = f"{selected_remote}/{target}"
      fetched_head = git("rev-parse", "--verify", f"refs/remotes/{upstream}")
      if fetched_head != heads[target]:
        raise GitConfigError(f"Remote branch {upstream} changed or was excluded from fetch; retry after checking its fetch configuration.")
      actual_upstream = git("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}", allowed=(0, 128))
      if configured_remote != selected_remote or merge_refs != [f"refs/heads/{target}"] or actual_upstream != upstream:
        if len(merge_refs) > 1:
          git("config", "--local", "--replace-all", f"branch.{branch}.merge", f"refs/heads/{target}")
        git("branch", f"--set-upstream-to={upstream}", branch)
        messages.append(f"Upstream repaired: {branch} -> {upstream}")
      else:
        messages.append(f"Upstream verified: {branch} -> {upstream}")
    messages.append("Git configuration verified.")
    return 0, "\n".join(messages)
  except (GitConfigError, OSError, subprocess.TimeoutExpired) as exc:
    messages.append(f"Git configuration repair failed: {exc}")
    return 1, "\n".join(messages)


def prepare_git_pull(repo_dir: str) -> tuple[int, str, str]:
  """Under repo_lock, fetch the selected branch and pin its single commit.

  Callers merge this object ID, never FETCH_HEAD: unrelated fetches can rewrite
  FETCH_HEAD between Git commands, even when the selected branch is correct.
  """
  rc, output = repair_git_config(repo_dir)
  if rc:
    return rc, output, ""
  try:
    proc = subprocess.run(
      ["git", "rev-parse", "--verify", "@{upstream}^{commit}"], cwd=repo_dir,
      capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15, **child_lock_kwargs(),
    )
    if proc.returncode:
      return proc.returncode, output + "\n" + proc.stderr.strip(), ""
    return 0, output, proc.stdout.strip()
  except (OSError, subprocess.TimeoutExpired) as exc:
    return 1, output + "\n" + str(exc), ""


def _branch_git(repo_dir: str, *args: str, allowed: tuple[int, ...] = (0,), timeout: int = 30) -> subprocess.CompletedProcess:
  try:
    result = subprocess.run(
      ["git", *args], cwd=repo_dir, capture_output=True, text=True, encoding="utf-8", errors="replace",
      timeout=timeout, **child_lock_kwargs(),
    )
  except (OSError, subprocess.TimeoutExpired) as exc:
    raise GitConfigError(str(exc)) from exc
  if result.returncode not in allowed:
    raise GitConfigError((result.stderr or result.stdout).strip() or f"git {args[0]} failed ({result.returncode})")
  return result


def _is_shallow(repo_dir: str) -> bool:
  return _branch_git(repo_dir, "rev-parse", "--is-shallow-repository").stdout.strip() == "true"


def shallow_branch_refs(repo_dir: str) -> tuple[str, str, list[str]] | None:
  """Read advertised branch names without fetching or modifying a shallow checkout."""
  if not _is_shallow(repo_dir):
    return None

  local = _branch_git(repo_dir, "for-each-ref", "--format=%(refname:lstrip=2)", "refs/heads").stdout
  remotes = _branch_git(repo_dir, "remote").stdout.split()
  remote_refs = []
  for remote in remotes:
    heads = _branch_git(repo_dir, "ls-remote", "--heads", "--", remote).stdout
    for line in heads.splitlines():
      _, sep, ref = line.partition("\t")
      if sep and ref.startswith("refs/heads/"):
        remote_refs.append(f"{remote}/{ref.removeprefix('refs/heads/')}")
  return local, "\n".join(remote_refs), remotes


def _map_branch_ref(pattern: str, ref: str) -> str | None:
  prefix, star, suffix = pattern.partition("*")
  if not star:
    return "" if ref == pattern else None
  if len(ref) >= len(prefix) + len(suffix) and ref.startswith(prefix) and ref.endswith(suffix):
    return ref[len(prefix):len(ref) - len(suffix)]
  return None


def _has_tracking_mapping(specs: list[str], source: str, tracking: str, remote: str) -> bool:
  mapped = False
  for spec in specs:
    if spec.startswith("^"):
      if _map_branch_ref(spec[1:], source) is not None:
        raise GitConfigError(f"{source} is excluded by the fetch configuration for {remote}")
      continue
    pattern, _, destination = spec.removeprefix("+").partition(":")
    wildcard = _map_branch_ref(pattern, source)
    if wildcard is not None and destination:
      if destination.replace("*", wildcard) != tracking:
        raise GitConfigError(f"{source} uses a custom tracking ref for {remote}")
      mapped = True

  return mapped


def sync_shallow_refs(repo_dir: str) -> tuple[int, str] | None:
  """Refresh the selected tracking ref. Full clones keep their normal fetch."""
  try:
    if not _is_shallow(repo_dir):
      return None
  except GitConfigError as exc:
    return 1, str(exc)
  return repair_git_config(repo_dir, shallow_sync=True)


def switch_shallow_branch(repo_dir: str, *, kind: str, branch: str, name: str, remote: str) -> tuple[str, str] | None:
  """Switch a picker selection using only its branch, returning (branch, Git output).

  None retains the existing checkout path for full clones and legacy clients.
  """
  if kind not in ("local", "remote") or not _is_shallow(repo_dir):
    return None

  name = (name or branch) if kind == "local" else name
  source = f"refs/heads/{name}"
  if not name or name.startswith("-"):
    raise GitConfigError("Invalid branch name")
  _branch_git(repo_dir, "check-ref-format", source)
  if kind == "remote" and remote not in _branch_git(repo_dir, "remote").stdout.split():
    raise GitConfigError(f"Unknown remote: {remote}")

  # Selecting an existing local branch preserves its configured upstream.
  local = _branch_git(repo_dir, "show-ref", "--verify", "--quiet", source, allowed=(0, 1))
  if kind == "local" or local.returncode == 0:
    result = _branch_git(repo_dir, "switch", "--no-guess", name, timeout=120)
    return name, (result.stdout + result.stderr).strip()

  tracking = f"refs/remotes/{remote}/{name}"
  key = f"remote.{remote}.fetch"
  specs = _branch_git(repo_dir, "config", "--get-all", key, allowed=(0, 1)).stdout.splitlines()
  mapped = _has_tracking_mapping(specs, source, tracking, remote)

  # An explicit refspec and empty refmap cannot pick up unrelated configured refs.
  # Keep the selected branch's ancestry so existing shallow boundaries stay intact.
  refspec = f"+{source}:{tracking}"
  fetched = _branch_git(repo_dir, "fetch", "--no-tags", "--no-recurse-submodules", "--refmap=", "--", remote, refspec, timeout=180)
  # A normal depth-1 single-branch clone needs this mapping for Git to resolve the
  # new upstream. Keep the original mapping and extend it only for this selection.
  if not mapped:
    _branch_git(repo_dir, "config", "--local", "--add", key, refspec)
  try:
    switched = _branch_git(repo_dir, "switch", "-c", name, "--track", tracking, timeout=120)
  except GitConfigError:
    if not mapped:
      _branch_git(repo_dir, "config", "--local", "--fixed-value", "--unset-all", key, refspec)
    raise
  return name, (fetched.stdout + fetched.stderr + switched.stdout + switched.stderr).strip()


def main() -> int:
  """Recovery terminal entry point; caller holds the repository lock."""
  import os

  rc, output, target = prepare_git_pull(os.getcwd())
  print(output, flush=True)
  if rc:
    return rc
  for args in (["reset", "--hard"], ["merge", "--ff-only", target]):
    rc = subprocess.call(["git", *args], **child_lock_kwargs())
    if rc:
      return rc
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
