from __future__ import annotations

import asyncio
import time
from contextlib import suppress
from typing import Any

from aiohttp import web
from openpilot.common import pv5_parked_dashcam
from openpilot.common.jetlink_status import diagnostics as jetlink_diagnostics
from openpilot.common.egpu_recovery_status import read_status as read_egpu_recovery

from openpilot.selfdrive.modeld.big_model import active_manifest, active_model_compiled, active_model_path, model_cache_dir
from openpilot.selfdrive.modeld.big_model_status import read_big_model_status, write_big_model_status
from openpilot.selfdrive.modeld.egpu_worker_progress import current_failure, saved_failure

from ..services.params import HAS_PARAMS, Params


def _params_bool(params: Any, key: str) -> bool:
  try:
    return bool(params.get_bool(key))
  except Exception:
    return False


def build_status_payload(params: Any | None = None) -> dict[str, Any]:
  params = params if params is not None else (Params() if HAS_PARAMS and Params is not None else None)
  hardware_seen = _params_bool(params, "UsbGpuHardwareSeen") if params is not None else False
  if not hardware_seen:
    return {"ok": True, "available": False}

  status = read_big_model_status(model_cache_dir()) or {}
  manifest = active_manifest()
  # Status describes the model being updated; active_manifest can still refer
  # to the previous model until the new download passes verification.
  same_model = manifest is not None and (not status or status.get("sha256") == manifest.sha256)
  phase = status.get("state")
  updating = phase in {"checking", "downloading", "verifying", "compiling", "error", "waiting_for_network", "installing"}
  try:
    compiled = active_model_compiled() if same_model and not updating else False
  except Exception:
    compiled = False
  if updating:
    state = phase
  elif compiled:
    state = "installed" if phase == "installed" else "compiled"
  elif same_model:
    state = "waiting_for_ignition" if phase == "waiting_for_ignition" else "ready"
  else:
    state = "checking"
  fallback_size = manifest.size if same_model else 0
  downloaded = int(status.get("downloaded_bytes", fallback_size))
  total = int(status.get("total_bytes", fallback_size))
  progress = round(min(100.0, max(0.0, downloaded * 100.0 / total)), 1) if total > 0 else None
  engaged = _params_bool(params, "IsEngaged") if params is not None else False
  active = (_params_bool(params, "UsbGpuActive") and not _params_bool(params, "UsbGpuLoading")) if params is not None else False
  error_code, detail = status.get('error_code'), status.get('detail')
  blocked = manifest is not None and (model_cache_dir() / 'precompiled' / manifest.sha256 / 'rejected').exists()
  if params is not None and _params_bool(params, 'UsbGpuStartupFailed') and not active:
    failure = current_failure(model_cache_dir(), manifest.sha256) if manifest else {}
    state, error_code = 'error', failure.get('error_code', 'runtime')
    worker = failure.get('worker') or {}
    stage = worker.get('stage')
    detail = f'Last worker stage: {stage}' if isinstance(stage, str) else None

  recovery = read_egpu_recovery() if not active else {}
  if recovery and recovery['state'] in ('waiting', 'recovering', 'ready'):
    state = 'recovery_ready' if recovery['state'] == 'ready' else 'recovering'
    error_code, detail = None, None
  elif recovery.get('state') == 'stopped':
    state, error_code, detail = 'recovery_stopped', None, None

  from openpilot.common.big_model_catalog import catalog
  displayed_sha = status.get('sha256') if status else (manifest.sha256 if manifest is not None else None)
  entry = next((row for row in catalog().values() if 'egpu' in row and row['egpu']['sha256'] == displayed_sha), None)
  return {
    "ok": True,
    "available": True,
    "display_name": entry['name'] if entry else None,
    "state": state,
    "model_id": status.get("model_id") if status else (manifest.model_id if manifest is not None else None),
    "sha256": status.get("sha256") if status else (manifest.sha256 if manifest is not None else None),
    "downloaded_bytes": downloaded,
    "total_bytes": total,
    "progress": progress,
    "detail": detail,
    "error_code": error_code,
    "retry_count": status.get("retry_count", 0),
    "retry_in_seconds": status.get("retry_in_seconds", 0),
    "active": active,
    "recovery": recovery,
    "started_at": status.get("started_at"),
    "updated_at": status.get("updated_at"),
    "compiled": compiled,
    "engaged": engaged,
    "can_restart": not blocked and error_code != 'rejected' and not recovery and same_model and not compiled and not engaged and state not in {
      "checking", "downloading", "verifying", "compiling", "waiting_for_network", "installing",
    },
  }


async def api_status(_request: web.Request) -> web.Response:
  # Keep optional hardware diagnostics independent from the model picker.
  # Only the catalog can authorize choices. Never synthesize a fallback list.
  try:
    payload = build_status_payload()
  except Exception:
    payload = {"ok": True, "available": False}
    payload["egpu_error"] = "egpu_status_unavailable"
  try:
    payload["jetlink"] = jetlink_diagnostics()
  except Exception:
    payload["jetlink"] = None
    payload["jetlink_error"] = "jetlink_diagnostics_unavailable"
  try:
    from openpilot.selfdrive.modeld.model_library import status
    payload["library"] = await asyncio.to_thread(status)
  except Exception:
    payload["library"] = None
    payload["library_error"] = "model_library_unavailable"
  return web.json_response(payload)


async def api_diagnostics(_request: web.Request) -> web.Response:
  manifest = active_manifest()
  failure = saved_failure(model_cache_dir(), manifest.sha256) if manifest else {}
  if not failure:
    return web.json_response({'ok': False, 'error': 'No matching saved eGPU failure report.'}, status=404)
  return web.json_response({'model_id': manifest.model_id, 'sha256': manifest.sha256, 'failure': failure},
                           headers={'Cache-Control': 'no-store',
                                    'Content-Disposition': 'attachment; filename="egpu-diagnostics.json"'})


def _compile_restart_vehicle_safe(params: Any) -> bool:
  try:
    road_state = params.get('IsOnroad'), params.get('IsOffroad')
    if road_state == (False, True):
      return True
    if road_state != (True, False):
      return False

    from openpilot.cereal import car, messaging

    encoded = params.get('CarParams')
    if not encoded:
      return False
    cp = messaging.log_from_bytes(encoded, car.CarParams)
    if not cp.brand or not cp.carFingerprint or cp.notCar:
      return False
    if cp.carFingerprint != 'KIA_PV5':
      return True
    if cp.brand != 'hyundai':
      return False

    # The web broker omits carState and carControl. Subscribe for this explicit
    # request only and give the three streams time to publish a fresh sample.
    services = ['carState', 'carControl', 'selfdriveState']
    sm = messaging.SubMaster(services)
    deadline = time.monotonic_ns() + 100_000_000
    while not all(sm.seen[s] for s in services):
      remaining_ms = (deadline - time.monotonic_ns()) // 1_000_000
      if remaining_ms <= 0:
        return False
      sm.update(min(20, remaining_ms))

    now = time.monotonic_ns()
    if not pv5_parked_dashcam.recording_allowed(sm, now):
      return False
    return pv5_parked_dashcam.telemetry_stationary(sm['carState'])
  except Exception:
    return False


async def api_compile_restart(_request: web.Request) -> web.Response:
  if not HAS_PARAMS or Params is None:
    return web.json_response({"ok": False, "error": "params unavailable"}, status=500)

  params = Params()
  payload = build_status_payload(params)
  if not payload.get("available"):
    return web.json_response({"ok": False, "error": "eGPU has never been connected"}, status=404)
  if payload.get("engaged"):
    return web.json_response({"ok": False, "error": "disengage openpilot and park before restarting"}, status=409)
  if not payload.get("can_restart"):
    return web.json_response({"ok": False, "error": "model is not ready for compilation", "state": payload.get("state")}, status=409)

  from openpilot.selfdrive.modeld.helpers import usbgpu_present

  if not usbgpu_present():
    return web.json_response({"ok": False, "error": "turn ignition on and wait for eGPU power"}, status=409)

  manifest = active_manifest()
  if manifest is None or active_model_path() is None:
    return web.json_response({"ok": False, "error": "verified model is unavailable"}, status=409)
  if not await asyncio.to_thread(_compile_restart_vehicle_safe, params):
    return web.json_response({"ok": False, "error": "disengage openpilot and park before restarting"}, status=409)
  write_big_model_status(model_cache_dir(), "waiting_for_ignition", model_id=manifest.model_id,
                         sha256=manifest.sha256, downloaded_bytes=manifest.size, total_bytes=manifest.size,
                         detail="restart requested; compilation will begin during boot")
  params.put_bool("DoReboot", True)
  return web.json_response({"ok": True, "reboot_requested": True})


async def api_library(request: web.Request) -> web.Response:
  from openpilot.common import big_model_catalog as catalog
  from openpilot.selfdrive.modeld import pv5_internal_model as internal_model, model_library as library
  try:
    body = await request.json()
    if not isinstance(body, dict) or set(body) != {'action', 'model'}:
      raise ValueError('invalid model action')
    action, key = body['action'], body['model']
    def select_internal(model):
      if model in (internal_model.VEGA, internal_model.CRUMBLY):
        internal_model.select(model)
        catalog.select_internal('cd210')
      elif model in catalog.INTERNAL:
        if internal_model.available():
          internal_model.select(internal_model.CD210)
        catalog.select_internal(model)
      else:
        raise ValueError('unknown internal model')
    selectors = {'select': catalog.select, 'select_internal': select_internal}
    if not isinstance(action, str) or action not in selectors or not isinstance(key, str):
      raise ValueError('unknown model action')
    await asyncio.to_thread(selectors[action], key)
  except (ValueError, OSError) as exc:
    return web.json_response({'ok': False, 'error': str(exc)}, status=409)

  # Persistence succeeded. A transient read error must not undo the selection
  # in the PV5 picker or claim that the requested model is already running.
  try:
    status = await asyncio.to_thread(library.status)
  except (ValueError, OSError) as exc:
    if await asyncio.to_thread(catalog.last_vehicle_is_pv5):
      return web.json_response({'ok': True, 'status_pending': True, 'library': None})
    return web.json_response({'ok': False, 'error': str(exc)}, status=409)
  return web.json_response({'ok': True, 'library': status})


def maintain_library_once():
  from openpilot.selfdrive.modeld.model_library import reconcile_retired
  if HAS_PARAMS and Params is not None:
    # The picker can save after the USB owner's last reconciliation but
    # before its ready status reaches disk. Reuse the existing slow pass.
    from openpilot.common import pv5_live_switch as live
    if live.Path('/TICI').is_file() and live.eligible():
      live.reconcile()
    params = Params()
    removed = reconcile_retired(params)
    if live.Path('/TICI').is_file():
      from openpilot.selfdrive.modeld.jetlink import pv5_ssd
      pv5_ssd.fetch_one(params)
    return removed
  return []


async def library_maintenance(app):
  async def run():
    while True:
      try:
        await asyncio.to_thread(maintain_library_once)
      except (OSError, ValueError):
        pass  # retry on the next offroad pass
      await asyncio.sleep(30)
  task = asyncio.create_task(run())
  try:
    yield
  finally:
    task.cancel()
    with suppress(asyncio.CancelledError):
      await task


def register(app: web.Application) -> None:
  app.cleanup_ctx.append(library_maintenance)
  app.router.add_get("/api/egpu/model", api_status)
  app.router.add_post("/api/egpu/model/library", api_library)
  app.router.add_get("/api/egpu/model/diagnostics", api_diagnostics)
  app.router.add_post("/api/egpu/model/compile-restart", api_compile_restart)
