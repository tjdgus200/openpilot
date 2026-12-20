"""PC-only regression coverage for deferred Crumbly boot preparation."""
import hashlib
from types import SimpleNamespace

import pytest

from openpilot.common import big_model_catalog, repo_update
from openpilot.selfdrive.modeld import internal_model as native


@pytest.fixture
def boot(tmp_path, monkeypatch):
  current = ["boot-1"]
  monkeypatch.setattr(repo_update, "LOCK_PATH", str(tmp_path / "repo.lock"))
  monkeypatch.setattr(big_model_catalog, "storage", lambda: tmp_path / "catalog.lock")
  monkeypatch.setattr(native, "ROOT", tmp_path / "cache")
  monkeypatch.setattr(native, "BOOT_PATH", tmp_path / "boot.json")
  monkeypatch.setattr(native, "available", lambda: True)
  monkeypatch.setattr(native, "boot_id", lambda: current[0])
  monkeypatch.setattr(native, "_build_identity", lambda: {"source": "test-build"})
  return current


def _select(key=native.CRUMBLY):
  native.ROOT.mkdir(parents=True, exist_ok=True)
  native.atomic_json(native.ROOT / "selection.json", {"selected": key})


def _write_verified_cache():
  artifact = native.ROOT / native.CRUMBLY / "model.pkl"
  artifact.parent.mkdir(parents=True, exist_ok=True)
  data = b"verified cached model"
  artifact.write_bytes(data)
  marker = {"identity": native._crumbly_identity(), "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest()}
  native.atomic_json(artifact.parent / "compiled.json", marker)
  return artifact


def _mock_worker(monkeypatch):
  calls = []

  def download(path, size, digest):
    calls.append("download")
    path.write_bytes(b"graph")

  def compile_model(onnx, pkl, *, crumbly=False):
    assert crumbly and onnx.read_bytes() == b"graph"
    calls.append("compile")
    data = b"compiled model"
    pkl.write_bytes(data)
    return {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}

  monkeypatch.setattr(native, "_download", download)
  monkeypatch.setattr(native, "_compile", compile_model)
  return calls


def test_cold_cache_defers_work_then_worker_success_finalizes(boot, monkeypatch):
  calls = _mock_worker(monkeypatch)
  _select()
  native.prepare_boot()
  assert native.pending() and not calls
  assert native.status()["state"] == "preparing"
  assert native.prepared_path() is None

  assert native.prepare_pending() is True
  assert calls == ["download", "compile"]
  assert native.pending()  # worker does not publish boot state
  native.finish_pending(True)
  assert native._boot()["state"] == "ready"
  assert native.prepared_path().read_bytes() == b"compiled model"
  native.finish_pending(True)  # same boot cannot be finalized again
  assert native._boot()["state"] == "ready"


def test_warm_cache_is_verified_and_skips_worker(boot, monkeypatch):
  _select()
  artifact = _write_verified_cache()
  calls = _mock_worker(monkeypatch)
  native.prepare_boot()
  assert native._boot()["state"] == "ready"
  assert native.prepared_path() == artifact
  assert calls == []


def test_invalid_cache_is_pending_and_timeout_falls_back(boot, monkeypatch):
  _select()
  artifact = _write_verified_cache()
  artifact.write_bytes(b"tampered")
  native.prepare_boot()
  assert native.pending()

  def timeout(*args, **kwargs):
    raise TimeoutError("worker timed out")

  monkeypatch.setattr(native, "_download", timeout)
  with pytest.raises(TimeoutError):
    native.prepare_pending()
  native.finish_pending(False)
  assert native._boot()["state"] == "fallback"
  assert native.status()["effective"] == native.CD210


def test_changed_selection_or_identity_rejects_stale_worker_result(boot, monkeypatch):
  calls = _mock_worker(monkeypatch)
  _select()
  native.prepare_boot()
  assert native.pending()
  native.atomic_json(native.ROOT / "selection.json", {"selected": native.CD210})
  assert native.prepare_pending() is False
  native.finish_pending(True)
  assert native._boot()["state"] == "fallback"
  assert native.status()["reboot_required"]
  assert calls == []

  boot[0] = "boot-2"
  _select()
  native.prepare_boot()
  monkeypatch.setattr(native, "_build_identity", lambda: {"tinygrad": "changed-build"})
  assert native.prepare_pending() is False
  native.finish_pending(False)
  assert native._boot()["state"] == "fallback"


def test_unavailable_non_pv5_does_not_prepare_or_finalize(boot, monkeypatch):
  calls = _mock_worker(monkeypatch)
  _select()
  monkeypatch.setattr(native, "available", lambda: False)
  native.prepare_boot()
  assert native._boot() == {}
  assert native.prepare_pending() is False
  native.finish_pending(True)
  assert calls == []
  cp = SimpleNamespace(brand="hyundai", carFingerprint="HYUNDAI_IONIQ_5_PE", notCar=False)
  assert not native.supported_car(cp)
  cp.carFingerprint = "KIA_PV5"
  cp.notCar = True
  assert not native.supported_car(cp)
