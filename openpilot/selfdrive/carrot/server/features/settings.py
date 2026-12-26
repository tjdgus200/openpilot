import asyncio
import os

from aiohttp import web

from openpilot.common import pv5_park_ssh

from ..config import UNIT_CYCLE
from ..services.device_info import (
  get_device_network_snapshot,
  get_device_setting_group_names,
  get_device_setting_values,
)
from ..services.param_changes import observe_param_values
from ..services.params import HAS_PARAMS, ParamKeyType, Params, get_param_values
from ..services.popular_values import read_popular_values_memory, schedule_popular_value_refresh
from ..services.setting_favorites import read_setting_favorites
from ..services.setting_profiles import read_setting_profiles
from ..services.setting_unit_index import read_setting_unit_index, update_setting_unit_index
from ..services.settings import (current_is_pv5_on_c3, current_vehicle_brand, current_vehicle_camera_scope,
                                 filter_settings_catalog_for_brand, get_settings_cached, settings_cache)
from ..services.ssh_keys import get_ssh_key_status

PV5_RUST_PARAM = "Pv5RustFast"


def _pv5_rust_status() -> dict:
  """Read the shared runtime snapshot; status collection is best-effort."""
  try:
    from openpilot.common.pv5_rust_status import snapshot
    status = snapshot()
    if isinstance(status, dict):
      return status
  except Exception:
    pass
  return {"requested": None, "latched": None, "enabled": False, "comma": "unknown", "jetson": "unknown",
          "comma_calls": 0, "jetson_calls": 0}


def _pv5_rust_status_text(status: dict, lang: str = "ko") -> str:
  labels = {
    "ko": {"off": "꺼짐", "missing": "라이브러리 없음", "ready": "준비됨", "active": "사용 중",
           "stale": "상태 오래됨", "invalid": "상태 오류", "unknown": "확인 필요"},
    "en": {"off": "off", "missing": "missing", "ready": "ready", "active": "active",
           "stale": "stale", "invalid": "invalid", "unknown": "unknown"},
    "zh": {"off": "关闭", "missing": "缺少实现", "ready": "就绪", "active": "运行中",
           "stale": "状态过期", "invalid": "状态无效", "unknown": "未知"},
  }
  names = {"ko": ("comma", "Jetson"), "en": ("comma", "Jetson"), "zh": ("comma", "Jetson")}[lang]
  words = labels[lang]
  comma = words.get(str(status.get("comma", "unknown")), words["unknown"])
  jetson = words.get(str(status.get("jetson", "unknown")), words["unknown"])
  try:
    comma_calls = max(0, int(status.get("comma_calls", 0)))
  except (TypeError, ValueError):
    comma_calls = 0
  try:
    jetson_calls = max(0, int(status.get("jetson_calls", 0)))
  except (TypeError, ValueError):
    jetson_calls = 0
  requested = bool(status.get("requested"))
  enabled = bool(status.get("enabled"))
  latched = status.get("latched", enabled)
  pending = latched is not None and requested != latched
  fallback_active = latched and not enabled and status.get("mode_known", True)
  if lang == "ko":
    prefix = "저장 상태 확인 중" if status.get("requested") is None else ("저장 ON" if requested else "저장 OFF")
    current = "확인 중" if latched is None else ("ON" if latched else "OFF")
    restart = " · 재부팅 후 적용" if pending else ""
    fallback = " · 기존 처리로 복귀" if fallback_active else ""
    return f"{prefix} · 이번 부팅 설정 {current}{restart}{fallback} · JetLink comma {comma} ({comma_calls}회), JetLink Jetson {jetson} ({jetson_calls}회)."
  if lang == "zh":
    prefix = "请求开启" if requested else "请求关闭"
    restart = "启动状态未知" if latched is None else ("等待重启" if pending else "无需重启")
    fallback = " · 回退到原实现" if fallback_active else ""
    return f"状态：{prefix} · {restart}{fallback} · JetLink comma {comma}（{comma_calls} 次），JetLink Jetson {jetson}（{jetson_calls} 次）。"
  prefix = "Requested ON" if requested else "Requested OFF"
  restart = "boot state unknown" if latched is None else ("restart pending" if pending else "no restart pending")
  fallback = " · legacy fallback" if fallback_active else ""
  return f"Status: {prefix} · {restart}{fallback} · JetLink comma {comma} ({comma_calls} calls), JetLink Jetson {jetson} ({jetson_calls} calls)."


def _settings_catalog_payload(cache_parts: tuple | None = None, vehicle_brand: str | None = None) -> dict:
  path = settings_cache["path"]
  camera_scope = current_vehicle_camera_scope()
  data, groups, _by_name, groups_list = cache_parts or get_settings_cached()
  brand = current_vehicle_brand() if vehicle_brand is None else vehicle_brand
  groups, groups_list, categories, _hidden_names = filter_settings_catalog_for_brand(
    groups, groups_list, settings_cache.get("categories"), brand, pv5=camera_scope == "pv5",
  )
  if any(item.get("name") == pv5_park_ssh.PARAM for item in groups.get("PV5", [])):
    if pv5_park_ssh.qualified():
      status = {
        "descr": "기기 등록 완료. SSH 검증 완료. ",
        "edescr": "Device enrolled. SSH verification complete. ",
        "cdescr": "设备已登记。SSH 验证已完成。 ",
      }
    elif pv5_park_ssh.registered():
      status = {
        "descr": "기기 등록 완료. SSH 검증 대기 중. ",
        "edescr": "Device enrolled. SSH verification pending. ",
        "cdescr": "设备已登记。等待 SSH 验证。 ",
      }
    else:
      status = {
        "descr": "최초 등록 필요. ",
        "edescr": "Device enrollment required. ",
        "cdescr": "需要先登记设备。 ",
      }
    groups = dict(groups)
    groups["PV5"] = [
      {**item, **{key: prefix + item.get(key, "") for key, prefix in status.items()}}
      if item.get("name") == pv5_park_ssh.PARAM else item
      for item in groups["PV5"]
    ]
  if any(item.get("name") == PV5_RUST_PARAM for item in groups.get("PV5", [])):
    state = _pv5_rust_status()
    groups = dict(groups)
    groups["PV5"] = [
      {**item,
       "descr": f"{_pv5_rust_status_text(state)} {item.get('descr', '')}",
       "edescr": f"{_pv5_rust_status_text(state, 'en')} {item.get('edescr', '')}",
       "cdescr": f"{_pv5_rust_status_text(state, 'zh')} {item.get('cdescr', '')}"}
      if item.get("name") == PV5_RUST_PARAM else item
      for item in groups["PV5"]
    ]
  return {
    "path": path,
    "apilot": data.get("apilot"),
    "camera_vehicle_scope": camera_scope,
    "groups": groups_list,
    "items_by_group": dict(groups),
    "categories": categories,
    "unit_cycle": UNIT_CYCLE,
    "has_params": HAS_PARAMS,
    "has_param_type": bool(ParamKeyType is not None and hasattr(Params(), "get_type")) if HAS_PARAMS else False,
  }


def _settings_snapshot_payload() -> dict:
  cache_parts = get_settings_cached()
  _data, _groups, by_name, _groups_list = cache_parts
  vehicle_brand = current_vehicle_brand()
  catalog = _settings_catalog_payload(cache_parts, vehicle_brand)
  visible_names = {
    item.get("name")
    for items in catalog["items_by_group"].values()
    for item in items
    if item.get("name")
  }
  values = get_param_values(
    list(visible_names),
    {name: by_name[name].get("default", 0) for name in visible_names},
  )
  # Entering settings is exactly when a value changed elsewhere would confuse
  # the user, so this is the read worth comparing against what we last knew.
  observe_param_values(values)
  ssh_status = get_ssh_key_status()
  favorites = [name for name in read_setting_favorites().get("favorites", []) if name in visible_names]
  return {
    "ok": True,
    "pv5ParkPhone": current_is_pv5_on_c3(),
    "settings": catalog,
    "values": values,
    "device_values": get_device_setting_values(ssh_status),
    # The web reads its Device tab parameter names from here rather than
    # restating them, so the two lists cannot drift apart.
    "device_groups": get_device_setting_group_names(),
    "device_network": get_device_network_snapshot(),
    "device_ssh": ssh_status,
    "favorites": favorites,
    "profiles": read_setting_profiles().get("profiles", []),
    "popular": read_popular_values_memory(),
    # Shipped with the snapshot so restoring the step multipliers costs no
    # extra round trip on first entry.
    "unit_index": read_setting_unit_index().get("units", {}),
    "pv5_rust_status": _pv5_rust_status(),
  }


def _compressed_json_response(payload: dict) -> web.Response:
  response = web.json_response(payload)
  response.headers["Cache-Control"] = "no-store"
  response.enable_compression()
  return response


def _missing_settings_response() -> web.Response | None:
  path = settings_cache["path"]
  if os.path.exists(path):
    return None
  return web.json_response({"ok": False, "error": f"settings file not found: {path}"}, status=404)


async def api_settings(request: web.Request) -> web.Response:
  missing = _missing_settings_response()
  if missing is not None:
    return missing

  try:
    return _compressed_json_response({"ok": True, **_settings_catalog_payload()})
  except Exception as e:
    return web.json_response({"ok": False, "error": str(e)}, status=500)


async def api_settings_snapshot(request: web.Request) -> web.Response:
  """Return all data required for the first settings entry in one request.

  The catalog is process-cached by services.settings. Favorites, profiles and
  popular values remain live per-device data, but are read together so the
  client does not create a four-request render barrier on its first visit.
  """
  missing = _missing_settings_response()
  if missing is not None:
    return missing

  try:
    schedule_popular_value_refresh(request.app)
    return _compressed_json_response(await asyncio.to_thread(_settings_snapshot_payload))
  except Exception as e:
    return web.json_response({"ok": False, "error": str(e)}, status=500)


async def api_setting_unit_index(request: web.Request) -> web.Response:
  units = await asyncio.to_thread(read_setting_unit_index)
  return web.json_response({"ok": True, "units": units.get("units", {})})


async def api_setting_unit_index_update(request: web.Request) -> web.Response:
  try:
    body = await request.json()
  except Exception:
    return web.json_response({"ok": False, "error": "invalid json"}, status=400)

  try:
    saved = await asyncio.to_thread(update_setting_unit_index, body)
    return web.json_response({"ok": True, "units": saved.get("units", {})})
  except Exception as e:
    return web.json_response({"ok": False, "error": str(e)}, status=500)


def register(app: web.Application) -> None:
  app.router.add_get("/api/settings", api_settings)
  app.router.add_get("/api/settings/snapshot", api_settings_snapshot)
  app.router.add_get("/api/setting_unit_index", api_setting_unit_index)
  app.router.add_post("/api/setting_unit_index", api_setting_unit_index_update)
