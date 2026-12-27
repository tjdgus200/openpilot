import json
import os
from copy import deepcopy
import threading
from typing import Any, Dict, List, Tuple

from ..config import DEFAULT_SETTINGS_PATH
from openpilot.selfdrive.carrot.cruise_gap import supported_gap_levels


_CAR_PARAMS_LOCK = threading.Lock()
_CAR_PARAMS_BYTES: bytes | None = None
_CAR_PARAMS_IDENTITY: tuple[str, str, bool, bool] | None = None


# mtime-based cache for carrot_settings.json
# - "path" is mutated by carrot_server.py at startup if --settings is passed
# - "mtime" tracks the last loaded file mtime so reload happens only on change
settings_cache: dict = {
  "path": DEFAULT_SETTINGS_PATH,
  "mtime": 0,
  "data": None,        # full json
  "groups": None,      # {group: [param,...]}
  "by_name": None,     # {name: param}
  "groups_list": None, # [{group, egroup, count}, ...]
  "categories": None,  # 대>중>소 트리 ([{id,ko,en,zh,groups:[...]}]) or None when no "menu"
  "pv5_camera_parts": None,  # catalog without camera correction settings for real PV5
}


def _param_text(value) -> str:
  if isinstance(value, bytes):
    return value.decode("utf-8", errors="ignore").strip()
  return str(value or "").strip()


def _current_car_params_identity(params=None) -> tuple[str, str, bool, bool] | None:
  """Decode the current persistent CarParams identity once per byte value."""
  global _CAR_PARAMS_BYTES, _CAR_PARAMS_IDENTITY
  if params is None:
    from .params import HAS_PARAMS, Params
    if not HAS_PARAMS or Params is None:
      return None
    params = Params()
  try:
    encoded = params.get("CarParamsPersistent")
    if not isinstance(encoded, bytes) or not encoded:
      return None
    with _CAR_PARAMS_LOCK:
      if encoded == _CAR_PARAMS_BYTES:
        return _CAR_PARAMS_IDENTITY
      from openpilot.cereal import car, messaging
      cp = messaging.log_from_bytes(encoded, car.CarParams)
      identity = (_param_text(cp.brand).lower(), _param_text(cp.carFingerprint).split(".")[-1],
                  bool(cp.notCar), bool(cp.passive))
      _CAR_PARAMS_BYTES, _CAR_PARAMS_IDENTITY = encoded, identity
      return identity
  except Exception:
    return None


_PV5_DISABLED_CAMERA_SETTINGS = frozenset({
  "CameraYawTrimDeg", "ModelRoadDaylight75", "ModelWideRoadDaylight75", "ShowModelDaylight75",
})
_RETIRED_CAMERA_SETTINGS = frozenset({
  "Pv5WideModelFov", "Pv5WideModelDown", "Pv5FovPreviewPitch", "Pv5CameraFovPreview",
  "Pv5ModelFovExposure", "Pv5RoadExposureAssist", "Pv5WideExposureAssist",
  "Pv5RoadLaneExposure", "Pv5WideLaneExposure",
})


def _is_pv5(identity) -> bool:
  return identity is not None and identity[:3] == ("hyundai", "KIA_PV5", False)


def current_is_pv5(params=None) -> bool:
  return _is_pv5(_current_car_params_identity(params))


def current_vehicle_camera_scope() -> str:
  identity = _current_car_params_identity()
  if identity is None or not all(identity[:2]):
    return "unknown"
  return "pv5" if _is_pv5(identity) else "other"


def unavailable_camera_settings(names, params=None) -> frozenset[str]:
  """Exclude retired keys and real-PV5 corrections from stale setting requests."""
  hidden = _RETIRED_CAMERA_SETTINGS.intersection(names)
  shared = _PV5_DISABLED_CAMERA_SETTINGS.intersection(names)
  if shared and current_is_pv5(params):
    hidden |= shared
  return hidden


def current_is_pv5_on_c3(params=None) -> bool:
  """Return true only for a real PV5 on C3 hardware; unknown is false."""
  identity = _current_car_params_identity(params)
  if identity is None:
    return False
  brand, fingerprint, not_car, passive = identity
  if brand != "hyundai" or fingerprint != "KIA_PV5" or not_car or passive:
    return False
  try:
    from openpilot.system.hardware import HARDWARE
    return HARDWARE.get_device_type() in ("tici", "tizi")
  except Exception:
    return False


def current_vehicle_brand(params=None) -> str:
  """Return the opendbc brand for the currently fingerprinted vehicle."""
  if params is None:
    from .params import HAS_PARAMS, Params
    if not HAS_PARAMS or Params is None:
      return ""
    params = Params()

  try:
    identity = _current_car_params_identity(params)
    if identity and identity[0]:
      return identity[0]
  except Exception:
    pass

  # CarName is available after fingerprinting and keeps the settings UI safe
  # if a damaged or older CarParamsPersistent value cannot be decoded.
  try:
    car_name = _param_text(params.get("CarName")).upper()
  except Exception:
    car_name = ""
  if car_name.startswith(("HYUNDAI", "KIA", "GENESIS")):
    return "hyundai"
  return ""


def read_settings_file(path: str) -> Dict[str, Any]:
  with open(path, "r", encoding="utf-8") as f:
    return json.load(f)


def group_index(settings: Dict[str, Any]) -> Tuple[Dict[str, list], Dict[str, Dict[str, Any]], List[Dict[str, Any]]]:
  groups: Dict[str, list] = {}
  by_name: Dict[str, Dict[str, Any]] = {}
  groups_list: List[Dict[str, Any]] = []

  params = settings.get("params", [])
  for p in params:
    g = p.get("group", "기타")
    if g == "기타":
        if "egroup" not in p: p["egroup"] = "Other"
        if "cgroup" not in p: p["cgroup"] = "其他"

    groups.setdefault(g, []).append(p)
    n = p.get("name")
    if n:
      by_name[n] = p

  # group list with egroup/cgroup guess
  for g, items in groups.items():
    egroup = None
    cgroup = None
    for it in items:
      if not egroup and it.get("egroup"):
        egroup = it.get("egroup")
      if not cgroup and it.get("cgroup"):
        cgroup = it.get("cgroup")
      if egroup and cgroup:
        break
    groups_list.append({
      "group": g,
      "egroup": egroup,
      "cgroup": cgroup,
      "count": sum(1 for item in items if not item.get("detail_parent") and not item.get("search_only")),
    })

  return groups, by_name, groups_list


def _label(node: Dict[str, Any]) -> Dict[str, Any]:
  return {"ko": node.get("ko"), "en": node.get("en"), "zh": node.get("zh")}


def build_menu_categories(data: Dict[str, Any], by_name: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]] | None:
  """Build the 대>중>소 tree from the optional top-level "menu" block.

  Returns None when no "menu" is present so the frontend falls back to the
  flat group_index view. Leaf "items" carry param *names* only; the frontend
  resolves definitions from items_by_group to avoid duplicating param data.

  Shape:
    [ {id, ko, en, zh,
       groups: [ {id, ko, en, zh, count,
                  sections: [ {id, ko, en, zh, items:[name,...]} ]} ]} ]

  A 중-group whose menu node holds params directly (no nested "groups") is
  normalized to a single label-less section.
  """
  menu = data.get("menu")
  if not menu:
    return None

  def join_labels(nodes: List[Dict[str, Any]], key: str) -> str | None:
    parts = [str(n.get(key) or "").strip() for n in nodes]
    parts = [p for p in parts if p]
    return " · ".join(parts) if parts else None

  def sections_from(nodes: List[Dict[str, Any]], parents: List[Dict[str, Any]] | None = None) -> List[Dict[str, Any]]:
    sections: List[Dict[str, Any]] = []
    parents = parents or []
    for node in nodes:
      path = parents + [node]
      children = node.get("groups") or []
      if children:
        sections.extend(sections_from(children, path))
        continue
      items = [n for n in node.get("params", []) if n in by_name]
      if not items:
        continue
      sections.append({
        "id": "__".join(str(n.get("id") or "") for n in path if n.get("id")),
        "ko": join_labels(path, "ko"),
        "en": join_labels(path, "en"),
        "zh": join_labels(path, "zh"),
        "items": items,
      })
    return sections

  cats: List[Dict[str, Any]] = []
  for cat in menu:
    groups_out: List[Dict[str, Any]] = []
    for grp in cat.get("groups", []):
      if "groups" in grp:
        sections = sections_from(grp["groups"])
      else:
        # params directly under the 중-group → single label-less section
        sections = [{"id": grp.get("id"), "ko": None, "en": None, "zh": None,
                     "items": [n for n in grp.get("params", []) if n in by_name]}]
      count = sum(
        1
        for section in sections
        for name in section["items"]
        if not by_name[name].get("detail_parent") and not by_name[name].get("search_only")
      )
      groups_out.append({**_label(grp), "id": grp.get("id"), "count": count, "sections": sections})
    cats.append({**_label(cat), "id": cat.get("id"), "groups": groups_out})
  return cats


# Stock route controls do not feed PV5's advisory-only OEM guidance.
STOCK_ROUTE_CONTROLS = frozenset({
  "VehicleNaviCurveControl", "VehicleNaviCurveMppControl", "VehicleNaviRampCurveControl",
  "VehicleNaviCurveSpeedFactor", "VehicleNaviCurveCtrlEnd", "VehicleNaviJunctionAssist",
  "VehicleNaviRouteDrive",
})


def filter_settings_catalog_for_brand(
  groups: Dict[str, list],
  groups_list: List[Dict[str, Any]],
  categories: List[Dict[str, Any]] | None,
  brand: str,
  *, pv5: bool = False,
) -> tuple[Dict[str, list], List[Dict[str, Any]], List[Dict[str, Any]] | None, set[str]]:
  """Return a catalog view with brand-restricted settings removed.

  The process cache remains brand-neutral because the same server helpers are
  also used by tests and tools. Filtering copies only the response structures
  that need changes and never mutates the cached source catalog.
  """
  normalized_brand = str(brand or "").strip().lower()
  hidden_names = {
    str(item.get("name"))
    for items in groups.values()
    for item in items
    if (item.get("pv5_only") and not pv5) or (
      normalized_brand and normalized_brand in {
        str(hidden_brand).strip().lower()
        for hidden_brand in item.get("hidden_brands", [])
      }
    )
  }
  if pv5:
    hidden_names.update(_PV5_DISABLED_CAMERA_SETTINGS)
  if pv5 and normalized_brand == "hyundai":
    hidden_names.update(item["name"] for items in groups.values() for item in items
                        if item.get("name") in STOCK_ROUTE_CONTROLS)
  if not hidden_names:
    return dict(groups), list(groups_list), categories, set()

  filtered_groups = {
    group: [item for item in items if item.get("name") not in hidden_names]
    for group, items in groups.items()
  }
  detail_names = {
    str(item.get("name"))
    for items in filtered_groups.values()
    for item in items
    if item.get("detail_parent")
  }
  search_only_names = {
    str(item.get("name"))
    for items in filtered_groups.values()
    for item in items
    if item.get("search_only")
  }
  filtered_groups_list = [
    {
      **group,
      "count": sum(
        1 for item in filtered_groups.get(group.get("group"), [])
        if not item.get("detail_parent") and not item.get("search_only")
      ),
    }
    for group in groups_list
  ]

  filtered_categories = deepcopy(categories) if categories is not None else None
  if filtered_categories is not None:
    for category in filtered_categories:
      visible_groups = []
      for group in category.get("groups", []):
        visible_sections = []
        for section in group.get("sections", []):
          section["items"] = [name for name in section.get("items", []) if name not in hidden_names]
          if section["items"]:
            visible_sections.append(section)
        group["sections"] = visible_sections
        group["count"] = sum(
          1
          for section in visible_sections
          for name in section["items"]
          if name not in detail_names and name not in search_only_names
        )
        if group["count"]:
          visible_groups.append(group)
      category["groups"] = visible_groups

  return filtered_groups, filtered_groups_list, filtered_categories, hidden_names


def current_max_gap_levels(params=None) -> int:
  if params is None:
    from .params import HAS_PARAMS, Params
    if not HAS_PARAMS or Params is None:
      return 4
    params = Params()
  try:
    return supported_gap_levels(params.get_int("LongitudinalPersonalityMax"))
  except Exception:
    return 3


def with_vehicle_gap_limits(cache_parts: tuple, maximum: int) -> tuple:
  setting = cache_parts[2].get("CruiseGapLevels")
  if setting is None:
    return cache_parts
  maximum = supported_gap_levels(maximum)
  setting = {**setting, "max": maximum, "default": maximum,
             "options": {locale: options[:maximum - 1] for locale, options in setting["options"].items()}}
  return _replace_catalog_item(cache_parts, setting)


def with_vehicle_longitudinal_mode(cache_parts: tuple, identity) -> tuple:
  """Keep mode 5 out of other vehicles' menus and write validation."""
  setting = cache_parts[2].get("LongitudinalControlMode")
  if setting is None or setting.get("max") != 5 or identity == ("hyundai", "KIA_PV5", False, False):
    return cache_parts
  return _replace_catalog_item(cache_parts, {
    **setting, "max": 4, "options": {locale: labels[:4] for locale, labels in setting["options"].items()},
  })


def with_vehicle_lateral_mode(cache_parts: tuple, identity) -> tuple:
  """Only offer the extra native filter on an identified, active PV5."""
  setting = cache_parts[2].get("LateralControlMode")
  if setting is None or setting.get("max") != 3 or identity == ("hyundai", "KIA_PV5", False, False):
    return cache_parts
  return _replace_catalog_item(cache_parts, {
    **setting, "max": 2, "options": {locale: labels[:2] for locale, labels in setting["options"].items()},
  })


def _replace_catalog_item(cache_parts: tuple, setting: dict) -> tuple:
  # Keep the process cache neutral when vehicle identification changes.
  data, groups, by_name, groups_list = cache_parts
  name = setting["name"]

  def adapted(items):
    return [setting if item.get("name") == name else item for item in items]
  return (
    {**data, "params": adapted(data["params"])},
    {group: adapted(items) for group, items in groups.items()},
    {**by_name, name: setting},
    groups_list,
  )


def get_settings_cached() -> Tuple[Dict[str, Any], Dict[str, list], Dict[str, Dict[str, Any]], List[Dict[str, Any]]]:
  path = settings_cache["path"]
  st = os.stat(path)
  mtime = int(st.st_mtime)
  if settings_cache["data"] is None or settings_cache["mtime"] != mtime:
    data = read_settings_file(path)
    data["params"] = [item for item in data.get("params", []) if item.get("name") not in _RETIRED_CAMERA_SETTINGS]
    groups, by_name, groups_list = group_index(data)
    pv5_data = {**data, "params": [item for item in data["params"] if item.get("name") not in _PV5_DISABLED_CAMERA_SETTINGS]}
    settings_cache.update({
      "mtime": mtime,
      "data": data,
      "groups": groups,
      "by_name": by_name,
      "groups_list": groups_list,
      "categories": build_menu_categories(data, by_name),
      "pv5_camera_parts": (pv5_data, *group_index(pv5_data)),
    })
  identity = _current_car_params_identity()
  parts = settings_cache["pv5_camera_parts"] if _is_pv5(identity) else (
    settings_cache["data"],
    settings_cache["groups"],
    settings_cache["by_name"],
    settings_cache["groups_list"],
  )
  parts = with_vehicle_gap_limits(parts, current_max_gap_levels())
  return with_vehicle_lateral_mode(with_vehicle_longitudinal_mode(parts, identity), identity)
