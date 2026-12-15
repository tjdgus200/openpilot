from openpilot.selfdrive.carrot.server.features.settings import _pv5_rust_status_text


def test_rust_toggle_reachable_from_pv5_menu(monkeypatch):
  from pathlib import Path
  from openpilot.selfdrive.carrot.server.features import settings
  from openpilot.selfdrive.carrot.server.services import settings as service
  data = service.read_settings_file(str(Path(__file__).resolve().parents[3] / 'carrot_settings.json'))
  groups, by_name, index = service.group_index(data)
  monkeypatch.setitem(settings.settings_cache, 'categories', service.build_menu_categories(data, by_name))
  monkeypatch.setattr(settings, '_pv5_rust_status', lambda: dict(requested=True, enabled=True, comma='active', comma_calls=35))
  catalog = settings._settings_catalog_payload((data, groups, by_name, index), 'hyundai')
  item, = [i for i in catalog['items_by_group']['PV5'] if i['name'] == 'Pv5RustFast']
  assert item['control'] == 'toggle' and item['default'] == 0 and '35회' in item['descr']
  assert [(c['id'], g['id']) for c in catalog['categories'] for g in c['groups']
          for s in g['sections'] if item['name'] in s['items']] == [('PV5', 'PV5_PERFORMANCE')]


def test_pv5_rust_status_text_shows_restart_and_live_usage():
  text = _pv5_rust_status_text({
    "requested": True,
    "enabled": False,
    "latched": True,
    "comma": "active",
    "jetson": "stale",
    "comma_calls": 17,
    "jetson_calls": 4,
  })
  assert "저장 ON" in text and "이번 부팅 설정 ON" in text
  assert "재부팅 후 적용" not in text
  assert "기존 처리로 복귀" in text
  assert "JetLink comma 사용 중 (17회)" in text
  assert "JetLink Jetson 상태 오래됨 (4회)" in text


def test_rust_pending_while_telemetry_unavailable():
  text = _pv5_rust_status_text(dict(requested=False, latched=True, mode_known=False))
  assert "저장 OFF" in text and "이번 부팅 설정 ON" in text and "재부팅 후 적용" in text
  assert "기존 처리로 복귀" not in text and "확인 필요" in text


def test_pv5_rust_status_text_distinguishes_disabled_and_missing():
  text = _pv5_rust_status_text({
    "requested": False,
    "enabled": True,
    "latched": True,
    "comma": "active",
    "jetson": "missing",
    "comma_calls": 0,
    "jetson_calls": 0,
  }, "en")
  assert "Requested OFF" in text
  assert "restart pending" in text
  assert "legacy fallback" not in text
  assert "JetLink comma active (0 calls)" in text
  assert "JetLink Jetson missing (0 calls)" in text


def test_pv5_rust_status_text_handles_unknown_and_malformed_counts():
  text = _pv5_rust_status_text({"comma": "other", "jetson": "invalid", "comma_calls": "bad"}, "zh")
  assert "JetLink comma 未知（0 次）" in text
  assert "JetLink Jetson 状态无效（0 次）" in text
