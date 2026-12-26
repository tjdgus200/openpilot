from types import SimpleNamespace

import pytest

from openpilot.system.ui.lib.application import FontWeight, GuiApplication


@pytest.mark.parametrize("defer", [True, False])
def test_language_font_loaded_once_on_demand(monkeypatch, defer):
  app = GuiApplication.__new__(GuiApplication)
  app._fonts = {}
  loads = []
  monkeypatch.setattr(app, "_resolve_font_path", lambda path: path)
  monkeypatch.setattr(app, "_load_font_path", lambda path, weight: loads.append(weight) or SimpleNamespace())
  monkeypatch.setattr(app, "_font_texture_valid", lambda font: False)
  app._load_fonts(None, defer_unifont=defer)
  assert app.has_font(FontWeight.NORMAL)
  assert app.has_font(FontWeight.UNIFONT) is not defer
  assert app.font(FontWeight.UNIFONT) is app.font(FontWeight.UNIFONT)
  assert loads.count(FontWeight.UNIFONT) == 1
  assert len(loads) == len(FontWeight)


def test_restricted_bootstrap_fonts_remain_restricted(monkeypatch):
  app = GuiApplication.__new__(GuiApplication)
  app._fonts = {}
  monkeypatch.setattr(app, "_resolve_font_path", lambda path: path)
  monkeypatch.setattr(app, "_load_font_path", lambda path, weight: SimpleNamespace())
  monkeypatch.setattr(app, "_font_texture_valid", lambda font: False)
  app._load_fonts((FontWeight.NORMAL,))
  with pytest.raises(KeyError):
    app.font(FontWeight.UNIFONT)
