from types import SimpleNamespace

from openpilot.common import big_model_catalog as catalog
from openpilot.selfdrive.modeld import parallax
from openpilot.selfdrive.modeld.jetlink import contracts


def test_pv5_label_cache_follows_model_and_preserves_live_v8(monkeypatch):
  calls = []
  rows = {"a": {"name": "First", "display_name": "Label"}, "b": {"name": "Second"}, "c": {"retired": True}}
  monkeypatch.setattr(catalog, "catalog", lambda: calls.append(1) or rows)
  monkeypatch.setattr(catalog, "model_spec", lambda key: {"sha256": key * 64})

  def name(key, cache=True):
    return contracts.model_name(SimpleNamespace(sha256=key * 64), cache_catalog=cache)

  contracts._cached_catalog_model_name.cache_clear()
  try:
    assert name("a") == name("a") == "Label" and len(calls) == 1
    assert name("b") == "Second" and name("a") == "Label" and len(calls) == 3
    assert name("c") == "App model cccccccccccc"
    assert name("a", False) == name("a", False) == "Label" and len(calls) == 6
    model = SimpleNamespace(sha256=parallax.PARALLAX_SHA)
    for state in (True, False, True):
      monkeypatch.setattr(contracts.px, "V8", state)
      assert ("NOO v8" in contracts.model_name(model, cache_catalog=True)) == state
    assert len(calls) == 6
  finally:
    contracts._cached_catalog_model_name.cache_clear()
