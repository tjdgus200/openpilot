import hashlib
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from openpilot.common.basedir import BASEDIR


TICI_DIR = Path(BASEDIR) / "openpilot/system/hardware/tici"


def _load_manifest(name: str) -> list[dict]:
  return json.loads((TICI_DIR / name).read_text(encoding="utf-8"))


def test_device_manifests_use_matching_carrot_bluetooth_images() -> None:
  c3 = {partition["name"]: partition for partition in _load_manifest("agnos-tici.json")}
  c4 = {partition["name"]: partition for partition in _load_manifest("agnos.json")}

  assert c3["boot"]["hash_raw"] == "9d1c81ef890edf349e0919260a850ab5d1f95162fbd4b262cfcd52d92c0ac0b8"
  assert c4["boot"]["hash_raw"] == "32a77ca06097efbec6f257c54be7bc3a3085de9e339571bec1eb561d57df66e4"
  assert c3["boot"] != c4["boot"]
  assert c3["system"] != c4["system"]
  assert c4["system"]["hash_raw"] == "39d2657fed4594647b1a13dfbb65af9f57cd7c6a77065e901211ea34144e334f"
  assert c3["system"]["hash_raw"] == "375c5d22335770ac08750660bb5b29a3331c550d6a9875b35f36b88af792ea44"
  assert "agnos-19.8-carrot-bt1" in c3["boot"]["url"]
  assert "agnos-20.8-carrot-bt1" in c4["boot"]["url"]
  assert "agnos-20.8-carrot-bt1" in c4["system"]["url"]
  assert "alt" not in c4["system"]
  assert "agnos-19.8-carrot-bt1" in c3["system"]["url"]
  assert "alt" not in c3["system"]


def test_c3_manifest_preserves_proven_legacy_firmware() -> None:
  c3 = {partition["name"]: partition for partition in _load_manifest("agnos-tici.json")}
  expected_hashes = {
    "xbl": "6710967ca9701f205d7ab19c3a9b0dd2f547e65b3d96048b7c2b03755aafa0f1",
    "xbl_config": "63922cfbfdf4ab87986c4ba8f3a4df5bf28414b3f71a29ec5947336722215535",
    "abl": "32a2174b5f764e95dfc54cf358ba01752943b1b3b90e626149c3da7d5f1830b6",
    "aop": "21370172e590bd4ea907a558bcd6df20dc7a6c7d38b8e62fdde18f4a512ba9e9",
    "devcfg": "d7d7e52963bbedbbf8a7e66847579ca106a0a729ce2cf60f4b8d8ea4b535d620",
  }

  assert {name: c3[name]["hash_raw"] for name in expected_hashes} == expected_hashes


def test_c3xl_keeps_the_installed_os_instead_of_selecting_a_manifest():
  for name in ("launch_env.sh", "launch_chffrplus.sh", "openpilot/system/updated/updated.py"):
    src = (Path(BASEDIR) / name).read_text(encoding="utf-8")
    assert "agnos-tici.json" not in src
    assert "agnos.json" not in src
    assert "handle_agnos_update" not in src


def test_offline_raylib_matches_lock():
  wheel = Path(BASEDIR) / "third_party/wheels/comma_deps_raylib-6.0.0.1.post103-py3-none-manylinux_2_28_aarch64.whl"
  digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
  assert "sha256:" + digest in (Path(BASEDIR) / "uv.lock").read_text(encoding="utf-8")
  assert "comma-deps-raylib==6.0.0.1.post103" in (Path(BASEDIR) / "launch_chffrplus.sh").read_text(encoding="utf-8")


@pytest.mark.parametrize("shared", [True, False])
def test_logger_uses_selected_ffmpeg_libraries(shared):
  # AGNOS 20.8 ships shared FFmpeg without a standalone x264 development library.
  ffmpeg = ["avformat", "avcodec", "swresample", "avutil"]
  static_libs = ["x264", "va", "va-drm", "drm"]
  env = Mock()
  namespace = {
    "arch": "larch64", "env": env, "common": "common", "messaging": "messaging", "visionipc": "visionipc",
    "ffmpeg_libs": ffmpeg if shared else ffmpeg + static_libs, "Import": Mock(), "GetOption": Mock(return_value=False),
  }
  script = Path(BASEDIR) / "openpilot/system/loggerd/SConscript"
  exec(compile(script.read_bytes(), str(script), "exec"), namespace)
  assert {c.args[0] for c in env.Program.call_args_list} == {"loggerd", "encoderd", "bootlog.cc"}
  for call in env.Program.call_args_list:
    libs = call.kwargs["LIBS"]
    assert all(lib in libs for lib in ffmpeg)
    assert all(libs.count(lib) == (0 if shared else 1) for lib in static_libs)
