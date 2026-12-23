"""C3XL app-only invariants. No device commands, external remotes or root access."""
from __future__ import annotations

import ast
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[3]
LAUNCH = (ROOT / "launch_chffrplus.sh").read_text()
ENV = (ROOT / "launch_env.sh").read_text()
UPDATED = (ROOT / "openpilot/system/updated/updated.py").read_text()
AGNOS = ROOT / "openpilot/system/hardware/tici/agnos.py"
BRANCH = "carrot-wip-3xl"


def shell_function(name):
  return LAUNCH.split("function " + name + " {", 1)[1].split("\n}", 1)[0]


@pytest.mark.parametrize("model", ["comma tici", "comma tizi", "comma mici", "c3xl", ""])
@pytest.mark.parametrize("stale", ["", "20.8-carrot-bt1"])
def test_boot_preserves_os(tmp_path, model, stale):
  (tmp_path / "model").write_bytes(model.encode() + b"\0")
  (tmp_path / "AGNOS").touch()
  (tmp_path / "VERSION").write_text("19.7-c3xl-dev\n")
  code = ENV + r'''
sudo() { echo "sudo $*"; [ "$1" != reboot ]; }
python3() { echo "python3 $*"; }
rm() { echo "rm $*"; }
reboot() { echo "reboot"; }
abctl() { echo "abctl $*"; }
show_agnos_update_failure() { echo "update failed"; }
echo "desired=$AGNOS_VERSION"
function agnos_init {
''' + shell_function("agnos_init") + "\n}\nagnos_init\n"
  code = code.replace("/sys/firmware/devicetree/base/model", "./model").replace("/VERSION", "./VERSION").replace("/AGNOS", "./AGNOS")
  result = subprocess.run(["bash", "-c", code], cwd=tmp_path, env={**os.environ, "AGNOS_VERSION": stale},
                          text=True, capture_output=True, timeout=5, check=True)
  assert "desired=19.7-c3xl-dev" in result.stdout
  assert "sudo chgrp gpu" in result.stdout and "sudo chmod 660" in result.stdout
  assert not any(s in result.stdout for s in ("abctl", "python3 ", "reboot", "sudo rm", "update failed"))


def updater_methods(namespace):
  nodes = ast.parse(UPDATED).body
  cls = next(n for n in nodes if isinstance(n, ast.ClassDef) and n.name == "Updater")
  nodes = [n for n in nodes if isinstance(n, ast.FunctionDef) and n.name == "handle_agnos_update"]
  nodes.extend(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name in ("target_branch", "fetch_update"))
  exec(compile(ast.Module(body=nodes, type_ignores=[]), "updated.py", "exec"), namespace)


@pytest.mark.parametrize("compatible", [True, False])
def test_background_update_is_app_only(tmp_path, monkeypatch, compatible):
  fake = Mock()
  monkeypatch.setitem(sys.modules, "openpilot.system.hardware.tici.agnos", fake)
  (tmp_path / "launch_env.sh").write_text(ENV if compatible else "export AGNOS_VERSION=stock\n")
  ns = dict(AGNOS=True, Path=Path, os=os, OVERLAY_MERGED=str(tmp_path), set_consistent_flag=Mock(),
            setup_git_options=Mock(), run=Mock(return_value=""), cloudlog=Mock(), finalize_update=Mock(),
            HARDWARE=Mock(), set_offroad_alert=Mock())
  updater_methods(ns)
  updater = SimpleNamespace(params=Mock(), target_branch=BRANCH)
  for stale in (None, "", "release-tizi", "carrot-wip"):
    updater.params.get.return_value = stale
    assert ns["target_branch"].fget(updater) == BRANCH
  if compatible:
    ns["fetch_update"](updater)
    ns["finalize_update"].assert_called_once()
  else:
    with pytest.raises(RuntimeError, match="C3XL"):
      ns["fetch_update"](updater)
    ns["finalize_update"].assert_not_called()
  assert not fake.mock_calls
  assert not any(c.args[0][0] != "git" for c in ns["run"].call_args_list)


def test_old_staged_app_cannot_replace_launcher(tmp_path):
  staged = tmp_path / "finalized"
  staged.mkdir()
  (staged / ".overlay_consistent").touch()
  for source, expected in [("export AGNOS_VERSION=stock", 1), (ENV, 0)]:
    (staged / "launch_env.sh").write_text(source)
    cmd = "function c3xl_update_ready {" + shell_function("c3xl_update_ready") + "\n}\nc3xl_update_ready"
    assert subprocess.run(["bash", "-c", cmd], env={**os.environ, "STAGING_ROOT": str(tmp_path)}).returncode == expected
  (staged / ".overlay_consistent").unlink()
  assert subprocess.run(["bash", "-c", cmd], env={**os.environ, "STAGING_ROOT": str(tmp_path)}).returncode == 1
  assert 'if c3xl_update_ready; then' in shell_function("launch")


def test_no_device_flash_or_slot_change(monkeypatch):
  spec = importlib.util.spec_from_file_location("c3xl_agnos", AGNOS)
  mod = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(mod)
  calls = Mock()
  monkeypatch.setattr(mod, "subprocess", calls)
  monkeypatch.setattr(mod, "os", calls)
  monkeypatch.setattr(mod, "Path", Mock(return_value=SimpleNamespace(is_file=lambda: True, exists=lambda: True)))
  for fn, args in [(mod.swap, ("missing.json", 1, None)), (mod.flash_agnos_update, ("missing.json", 1, None)),
                   (mod.get_partition_path, (1, {"name": "boot"}))]:
    with pytest.raises(RuntimeError, match="C3XL"):
      fn(*args)
  assert not calls.mock_calls


def test_no_legacy_writer():
  assert not (AGNOS.parent / "updater").exists()
  assert "abctl" not in LAUNCH and "agnos.py" not in LAUNCH
  assert "flash_agnos_update" not in UPDATED



def test_missing_version_never_requests_an_os(tmp_path):
  result = subprocess.run(["bash", "-c", ENV.replace("/VERSION", "./VERSION") + '\necho "os=$AGNOS_VERSION"'],
                          cwd=tmp_path, env={**os.environ, "AGNOS_VERSION": "stale"}, text=True, capture_output=True, check=True)
  assert result.stdout.strip() == "os="


def load_functions(path, names, **namespace):
  nodes = [n for n in ast.parse((ROOT / path).read_text()).body if isinstance(n, ast.FunctionDef) and n.name in names]
  assert len(nodes) == len(names)
  exec(compile(ast.Module(body=nodes, type_ignores=[]), path, "exec"), namespace)
  return namespace


@pytest.mark.parametrize("compatible", [True, False])
def test_web_pull_checks_pinned_commit(compatible):
  target = "f" * 40
  git = Mock(return_value=ENV if compatible else "export AGNOS_VERSION=stock")
  shell = Mock()
  shell.run.return_value = SimpleNamespace(returncode=0, stdout=target + "\n")
  ns = load_functions("openpilot/selfdrive/carrot/server/services/git_config.py", ["prepare_git_pull"],
                      subprocess=shell, Path=Mock(), repair_git_config=Mock(return_value=(0, "")),
                      child_lock_kwargs=lambda: {}, _git=git, GitConfigError=RuntimeError)
  status, _, selected = ns["prepare_git_pull"]("repo")
  git.assert_called_once_with("repo", "show", target + ":launch_env.sh")
  assert (status, selected) == ((0, target) if compatible else (1, ""))


def test_web_and_recovery_keep_app_only_branch():
  web = load_functions("openpilot/selfdrive/carrot/server/features/tools/actions.py", ["validate_action", "normalize_action"],
                       Path=Mock(), KNOWN_TOOL_ACTIONS={"git_pull"})
  for action in ("git_checkout", "git_reset_repo_fetch", "git_reset_repo_checkout", "git_remote_set"):
    assert web["validate_action"](action)[1] == "C3XL_BRANCH_REQUIRED"
  assert web["validate_action"]("git_pull") is None
  recovery = load_functions("openpilot/selfdrive/carrot/recovery/server.py", ["_git_action"], os=Mock())
  for action in ("git_checkout", "git_checkout_commit", "git_reset_repo"):
    result = recovery["_git_action"](action, {})
    assert not result["ok"] and "C3XL" in result["error"]


@pytest.mark.parametrize("markers,expected", [(set(), False), ({"/AGNOS"}, True), ({"/TICI"}, True), ({"/TICI", "/AGNOS"}, True)])
def test_board_detection_without_legacy_marker(markers, expected):
  fake_os = SimpleNamespace(path=SimpleNamespace(isfile=markers.__contains__))
  hardware = (ROOT / "openpilot/system/hardware/__init__.py").read_text()
  nodes = [n for n in ast.parse(hardware).body if isinstance(n, ast.Assign)]
  ns = {"os": fake_os}
  exec(compile(ast.Module(body=nodes, type_ignores=[]), "hardware", "exec"), ns)
  assert ns["TICI"] is expected and ns["PC"] is not expected
  src = (ROOT / "SConstruct").read_text().split("# Detect platform", 1)[1].split("pkg_names =", 1)[0]
  for machine in ("aarch64", "x86_64"):
    ns.update(platform=SimpleNamespace(system=lambda: "Linux"), subprocess=Mock())
    ns["subprocess"].check_output.return_value = machine
    exec(src, ns)
    assert ns["arch"] == ("larch64" if expected and machine == "aarch64" else machine)


@pytest.mark.parametrize("action", ["install", "activate", "confirm", "rollback", "ensure-boot", "install-prepared"])
def test_no_kernel_trial_on_3xl(monkeypatch, capsys, action):
  import argparse
  main = load_functions("scripts/usbpd_kernel_trial.py", ["main"], argparse=argparse)["main"]
  monkeypatch.setattr(sys, "argv", ["kernel_trial", action])
  with pytest.raises(SystemExit) as exc:
    main()
  assert exc.value.code == 2 and "C3XL preserves" in capsys.readouterr().err


def test_reset_does_not_enable_ssh_or_seed_default_keys():
  launch = shell_function("launch")
  for key in ("SshEnabled", "GithubSshKeys", "GithubUsername", "/usr/comma/setup_keys"):
    assert key not in launch


def test_vendor_boot_resolves_app_graphics_locally(tmp_path):
  (tmp_path / "AGNOS").touch()
  (tmp_path / "VERSION").write_text("19.7-c3xl-dev\n")
  code = """ensure_python_package() { echo "$2"; return 0; }
function bootstrap_runtime_dependencies {
""" + shell_function("bootstrap_runtime_dependencies") + "\n}\nbootstrap_runtime_dependencies"
  code = code.replace("/VERSION", "./VERSION").replace("/AGNOS", "./AGNOS").replace("/TICI", "./TICI")
  calls = subprocess.run(["bash", "-c", code], cwd=tmp_path, text=True, capture_output=True, check=True).stdout.splitlines()
  assert calls.count("comma-deps-raylib==6.0.0.1.post103") == 1
  assert "comma-deps-acados==0.2.2.post103" in calls
  assert "--target" in shell_function("install_runtime_python_package")
