#!/usr/bin/env python3
"""Carrot's shared CPU map renderer; model, Web and USB reuse the same image."""
import os
import time

import numpy as np

from openpilot.selfdrive.navigation.helpers import ParkedPosition
from openpilot.selfdrive.navigation.jetlink_demand import jetlink_map_demand
from openpilot.selfdrive.navigation.local_tiles import PV5_BASEMAP_PATH, is_pv5, local_revision, open_local_basemap
from openpilot.selfdrive.navigation.map_client import KR_V8_ID, live_map_frame_id
from openpilot.selfdrive.navigation.mapbox_tiles import MapboxTransientError
from openpilot.selfdrive.navigation.pmtiles import PMTiles
from openpilot.selfdrive.navigation.preview import write_preview, preview_fresh, WEB_DEMAND_PATH
from openpilot.selfdrive.navigation.renderer import SIZE, MapRenderer, Position
from openpilot.selfdrive.navigation.route import RouteTracker, route_coordinates
from openpilot.selfdrive.navigation.source import vehicle_instruction_deadline, vehicle_route_status
from openpilot.selfdrive.navigation.vehicle_navi_route import VehicleNaviRouteSynthesizer, write_ramp_status, write_turn_status
from openpilot.selfdrive.navigation.pv5_vehicle_navi_route import VehicleNaviRouteSynthesizer as Pv5RouteSynthesizer


def stock_navi_map_active(sm, route_id: int, tracker, fresh_tbt: bool, enabled: bool) -> bool:
  """True when stock-navi 0x2A3 TBT should synthesize a local Mapbox-tile route."""
  if not (enabled and tracker is None and route_id != 0 and fresh_tbt):
    return False
  if (sm.alive.get('carrotNavi', False) and sm.valid.get('carrotNavi', False) and
      getattr(sm['carrotNavi'], 'connected', False)):
    return False
  if not sm.valid.get('carrotMan', False):
    return False
  cm = sm['carrotMan']
  guidance_only = (
    sm.valid.get('carState', False) and
    getattr(sm['carState'], 'vehicleNaviTurnInfo', -1) in (9, 10)
  )
  if not (cm.vehicleNaviAvailable and (cm.xTurnInfo > 0 or guidance_only)):
    return False
  if cm.nGoPosDist > 0 or cm.nGoPosTime > 0:
    return False
  if hasattr(cm, 'externalRouteActive'):
    return not bool(cm.externalRouteActive)
  if cm.remote:
    return False
  return cm.activeCarrot not in (1, 2, 3)


MAP_RETRY_MIN_SECONDS = 2.
MAP_RETRY_MAX_SECONDS = 30.
MAP_RESET_AFTER_FAILURES = 5


def map_retry_policy(exc: BaseException, failures: int) -> tuple[float, bool]:
  """(retry delay, discard renderer) after the failures-th consecutive map failure.

  A tile download failure (OSError) on a patchy hotspot used to discard the renderer, and with it every decoded
  tile, and publish a black map for 30 s. On 0000039c (2026-11-30) every stock-route render failed this way, so the
  nav model drove 25 minutes on an empty map. Keep the cache across network errors and retry quickly; rebuild
  only for non-network errors or a persistent outage.
  """
  delay = min(MAP_RETRY_MAX_SECONDS, MAP_RETRY_MIN_SECONDS * 2 ** min(4, max(0, failures - 1)))
  reset = not isinstance(exc, OSError) or failures >= MAP_RESET_AFTER_FAILURES
  return delay, reset


# ATC needs the city-turn angle even when no consumer wants the nav map image (no Jetson/USB GPU attached).
TURN_PROBE_INTERVAL_S = .5


def render_interval(cpu_seconds):
  # At most 10 Hz / approximately 10% of one CPU. A >40 ms render can cause
  # the model's unchanged 500 ms freshness gate to reject the map.
  return max(.1, cpu_seconds * 10)


def map_provider_settings(params, demand, vehicle_claimed):
  from openpilot.selfdrive.navigation.mapbox_tiles import mapbox_access_token, raw_mapbox_token
  raw = raw_mapbox_token(params)
  revision = local_revision(PV5_BASEMAP_PATH) if demand and not raw else None
  needs_identity = vehicle_claimed or revision is not None or (demand and bool(raw))
  pv5 = needs_identity and is_pv5(params.get('CarParams'))
  token = mapbox_access_token(params, pv5=pv5, raw=raw)
  if pv5 and demand and raw and not token:
    revision = local_revision(PV5_BASEMAP_PATH)
  if not pv5:
    revision = None
  return token, revision, pv5


def map_demand(params, *, now):
  # Missing state from older modeld retains the old conservative eGPU demand.
  # The flag describes the LOADED model, never a next-boot model selection.
  local = params.get_bool('UsbGpuActive') and params.get('UsbGpuNavModel') is not False
  preview = params.get_int('ClusterHudScreenMode') == 7 or preview_fresh(WEB_DEMAND_PATH)
  return bool(local or jetlink_map_demand(now=now) or preview), preview


def pv5_live_map_model():
  from openpilot.common import pv5_live_switch as live

  status = live.read('carrot-jetlink-model.json')
  model = status.get('live_model')
  if not isinstance(model, str) or not live.fresh(status, 2.5):
    return None, False
  pin = live.pins().get(model)
  if pin is None or status.get('sha256') != pin[1]:
    return None, False
  return model, status.get('nav_model') is True


def main():
  from openpilot.common.params import Params

  # The manager starts mapsd only onroad. Use this ignition's fingerprint,
  # never a persistent identity left by a different car.
  if is_pv5(Params().get('CarParams', block=True)):
    return _pv5_main()
  return _stock_main()


def _stock_main():
  from openpilot.selfdrive.navigation.tiles import RemoteTiles
  from openpilot.selfdrive.navigation.mapbox_tiles import MapboxTiles
  import openpilot.cereal.messaging as messaging
  from openpilot.common.params import Params
  from msgq.visionipc import VisionIpcServer, VisionStreamType
  from openpilot.common.realtime import Ratekeeper
  from openpilot.common.runtime_diagnostics import RuntimeDiagnostics
  from openpilot.common.swaglog import cloudlog

  # Auxiliary work shares only the little cores. Never compete at FIFO priority
  # with camera/control, radar, driving model or DM on cores 4..7.
  if hasattr(os, 'sched_setaffinity'):
    os.sched_setscheduler(0, os.SCHED_OTHER, os.sched_param(0))
    allowed = os.sched_getaffinity(0) & {0, 1, 2, 3}
    if allowed:
      os.sched_setaffinity(0, allowed)
    os.nice(15)
  sm = messaging.SubMaster(['carrotMan', 'carrotNavi', 'gpsLocation', 'gpsLocationExternal', 'navRoute', 'navInstructionCarrot', 'carState'])
  position = ParkedPosition()
  server = VisionIpcServer('mapsd')
  server.create_buffers_with_sizes(VisionStreamType.VISION_STREAM_MAP, 4, SIZE, SIZE, SIZE * SIZE, SIZE, SIZE * SIZE)
  server.start_listener()
  params = Params()
  demand_checked, demand = 0., False
  vehicle_navi_route_drive = False
  mapbox_token = ''
  archive_created = 0.
  diagnostics = RuntimeDiagnostics('mapsd', cloudlog.event, interval=5.)
  rk = Ratekeeper(10., print_delay_threshold=None)
  route, tracker, archive, renderer = np.empty((0, 2)), None, None, None
  synthesizer = VehicleNaviRouteSynthesizer()
  retry_at = next_render = next_preview = next_turn_probe = 0.
  last_turn_status = last_ramp_status = None
  map_failures = 0
  was_ready = False
  route_id = 0
  image = np.zeros((SIZE, SIZE), np.uint8)
  try:
    while True:
      sm.update(0)
      now = time.monotonic()
      if sm.updated['navRoute'] and sm['navRoute'].carrotRouteId != route_id:
        route_id = sm['navRoute'].carrotRouteId
        route = route_coordinates(sm['navRoute']) if sm.valid['navRoute'] else np.empty((0, 2))
        tracker = RouteTracker(route) if route_id and 2 <= len(route) <= 4096 and np.isfinite(route).all() else None
        synthesizer.reset()
        next_render = 0.
      gps = position.update(sm)
      fresh_tbt = sm.valid['navInstructionCarrot'] and 0 <= now - sm.recv_time['navInstructionCarrot'] < 2.
      # Navigation without usable position/instruction immediately publishes black.
      if now >= demand_checked:
        demand = (params.get_bool('UsbGpuActive') or jetlink_map_demand(now=now) or
                  params.get_int('ClusterHudScreenMode') == 7 or preview_fresh(WEB_DEMAND_PATH))
        vehicle_navi_route_drive = params.get_bool('VehicleNaviRouteDrive')
        raw_token = os.environ.get('MAPBOX_TOKEN', '').strip() or params.get('MapboxPublicKey') or ''
        if isinstance(raw_token, bytes):
          raw_token = raw_token.decode('utf-8', errors='ignore')
        token = raw_token.strip()
        if token != mapbox_token or (archive is not None and now - archive_created >= 3600):
          if archive is not None:
            archive.close()
          archive = renderer = None
          synthesizer.reset()
          if token != mapbox_token:
            map_failures = 0
          retry_at = next_render = 0.
          mapbox_token = token
        demand_checked = now + 1.
      stock_navi_mode = stock_navi_map_active(sm, route_id, tracker, fresh_tbt, vehicle_navi_route_drive)
      if not stock_navi_mode:
        synthesizer.reset()
      ready = demand and (tracker is not None or stock_navi_mode) and gps is not None and fresh_tbt
      if stock_navi_mode and not ready and gps is not None and now >= next_turn_probe and now >= retry_at:
        next_turn_probe = now + TURN_PROBE_INTERVAL_S
        try:
          if renderer is None:
            archive = MapboxTiles(mapbox_token) if mapbox_token else PMTiles(RemoteTiles())
            archive_created = now
            renderer = MapRenderer(archive)
          synthesizer.synthesize(gps, sm['navInstructionCarrot'], renderer, now=now)
        except (OSError, ValueError, RuntimeError) as exc:
          map_failures += 1
          delay, reset = map_retry_policy(exc, map_failures)
          cloudlog.warning(f'mapsd: turn probe map unavailable ({type(exc).__name__}: {exc}); '
                           f'retry in {delay:.0f} seconds, failures={map_failures}, reset={reset}')
          if reset:
            if archive is not None:
              archive.close()
            archive = renderer = None
            synthesizer.reset()
          retry_at = time.monotonic() + delay
      if now >= next_render or (was_ready and not ready):
        started, cpu_started = time.monotonic(), time.process_time()
        image.fill(0)
        valid = False
        reason = ('idle' if not demand else 'route' if (tracker is None and not stock_navi_mode)
                  else 'position' if gps is None else 'instruction' if not fresh_tbt else 'tiles')
        rendered_route_points = len(route)
        try:
          if ready and now >= retry_at:
            if renderer is None:
              archive = MapboxTiles(mapbox_token) if mapbox_token else PMTiles(RemoteTiles())
              archive_created = now
              renderer = MapRenderer(archive)
            if tracker is not None:
              advance = gps.speed * max(0., now - gps.time)
              pose = tracker.update_pose(gps.longitude, gps.latitude, advance)
              render_route = route
              rendered_route_points = len(render_route)
            else:
              synthesized = synthesizer.synthesize(gps, sm['navInstructionCarrot'], renderer, now=started)
              if synthesized is not None:
                render_route, pose = synthesized
                rendered_route_points = len(render_route)
              else:
                render_route, pose = None, None
            # Fetch only the current view; do not prefetch a whole country/route.
            if pose is not None and render_route is not None:
              lon, lat, bearing = pose
              result = renderer.render(Position(lat, lon, bearing), render_route)
            else:
              result = None
            valid = result is not None and result.valid
            reason = ('ready' if valid
                      else 'tiles' if (tracker is None and pose is None and synthesizer.last_failure == 'tiles')
                      else 'route_match' if (tracker is None and pose is None)
                      else 'route_position' if pose is None else 'tiles')
            if valid:
              image = result.image
              map_failures = 0
        except (OSError, ValueError, RuntimeError) as exc:
          map_failures += 1
          delay, reset = map_retry_policy(exc, map_failures)
          cloudlog.warning(f'mapsd: map unavailable ({type(exc).__name__}: {exc}); '
                           f'retry in {delay:.0f} seconds, failures={map_failures}, reset={reset}')
          if reset:
            if archive is not None:
              archive.close()
            archive = renderer = None
            synthesizer.reset()
          retry_at = time.monotonic() + delay
        finished = time.monotonic()
        if finished - started >= .5:
          image.fill(0)
          valid = False
          reason = 'slow'
        cpu = time.process_time() - cpu_started
        next_render = finished + (render_interval(cpu) if valid else max(1., render_interval(cpu)))
        # Timestamp at render START prevents a slow tile request looking fresh.
        server.send(VisionStreamType.VISION_STREAM_MAP, image.tobytes(), rk.frame,
                    route_id, int(started * 1e9))
        if finished >= next_preview:
          write_preview(image, reason=reason)
          next_preview = finished + .5
        if diagnostics.enabled:
          diagnostics.record(render_ms=(finished - started) * 1000, cpu_ms=cpu * 1000,
                             context={'map_valid': valid, 'route_points': rendered_route_points, 'interval': render_interval(cpu),
                                      'parked_position_hold': position.held, 'stock_navi_route': stock_navi_mode,
                                      'synth_failure': synthesizer.last_failure if stock_navi_mode else None})
      turn_status = synthesizer.turn_status if stock_navi_mode else None
      if turn_status != last_turn_status:
        write_turn_status(turn_status)
        last_turn_status = turn_status
      ramp_status = synthesizer.ramp_status if stock_navi_mode else None
      if ramp_status != last_ramp_status:
        write_ramp_status(ramp_status)
        last_ramp_status = ramp_status
      was_ready = ready
      rk.keep_time()
  finally:
    if archive is not None:
      archive.close()


def _pv5_main():
  from openpilot.selfdrive.navigation.tiles import OfficialTilesAccessDenied, RemoteTiles
  from openpilot.selfdrive.navigation.mapbox_tiles import MapboxTiles
  import openpilot.cereal.messaging as messaging
  from openpilot.common.params import Params
  from msgq.visionipc import VisionIpcServer, VisionStreamType
  from openpilot.common.realtime import Ratekeeper
  from openpilot.common.runtime_diagnostics import RuntimeDiagnostics
  from openpilot.common.swaglog import cloudlog

  # Auxiliary work shares only the little cores. Never compete at FIFO priority
  # with camera/control, radar, driving model or DM on cores 4..7.
  if hasattr(os, 'sched_setaffinity'):
    os.sched_setscheduler(0, os.SCHED_OTHER, os.sched_param(0))
    allowed = os.sched_getaffinity(0) & {0, 1, 2, 3}
    if allowed:
      os.sched_setaffinity(0, allowed)
    os.nice(15)
  sm = messaging.SubMaster(['carrotMan', 'gpsLocation', 'gpsLocationExternal', 'navRoute', 'navInstructionCarrot', 'carState'])
  position = ParkedPosition()
  server = VisionIpcServer('mapsd')
  server.create_buffers_with_sizes(VisionStreamType.VISION_STREAM_MAP, 4, SIZE, SIZE, SIZE * SIZE, SIZE, SIZE * SIZE)
  server.start_listener()
  params = Params()
  demand_checked, demand, preview_demand = 0., False, False
  kr_v8_map_heading = False
  live_map_model = None
  try:
    from openpilot.common.big_model_catalog import effective_id
    kr_v8_boot_model = effective_id() == 'n16-kr-v8'
  except (OSError, ValueError, KeyError, TypeError) as exc:
    kr_v8_boot_model = False
    cloudlog.error('mapsd: unable to resolve boot model identity (%s)', type(exc).__name__)
  mapbox_token = ''
  basemap_revision = None
  tile_reason = 'tiles'
  archive_created = 0.
  diagnostics = RuntimeDiagnostics('mapsd', cloudlog.event, interval=5.)
  rk = Ratekeeper(10., print_delay_threshold=None)
  route, tracker, archive, renderer = np.empty((0, 2)), None, None, None
  retry_at = next_render = next_preview = 0.
  map_failures = 0
  was_ready = False
  route_id = 0
  pv5 = False
  vehicle_route = Pv5RouteSynthesizer()
  image = np.zeros((SIZE, SIZE), np.uint8)
  try:
    while True:
      sm.update(0)
      now = time.monotonic()
      if sm.updated['navRoute'] and sm['navRoute'].carrotRouteId != route_id:
        vehicle_route.reset()
        route_id = sm['navRoute'].carrotRouteId
        route = route_coordinates(sm['navRoute']) if sm.valid['navRoute'] else np.empty((0, 2))
        tracker = RouteTracker(route) if route_id and 2 <= len(route) <= 4096 and np.isfinite(route).all() else None
        next_render = 0.
      gps = position.update(sm)
      fresh_tbt = sm.valid['navInstructionCarrot'] and 0 <= now - sm.recv_time['navInstructionCarrot'] < 2.
      instruction = sm['navInstructionCarrot']
      vehicle_claimed, vehicle_paired = vehicle_route_status(sm['navRoute'], instruction)
      # Navigation without usable position/instruction immediately publishes black.
      if now >= demand_checked:
        demand, preview_demand = map_demand(params, now=now)
        candidate_model, candidate_nav = pv5_live_map_model()
        demand = demand or candidate_nav
        token, revision, current_pv5 = map_provider_settings(params, demand, vehicle_claimed)
        if (token != mapbox_token or revision != basemap_revision or (token and current_pv5 != pv5) or
            (archive is not None and now - archive_created >= 3600)):
          if archive is not None:
            archive.close()
          archive = renderer = None
          vehicle_route.reset()
          retry_at = next_render = 0.
          map_failures = 0
          mapbox_token = token
          basemap_revision = revision
          tile_reason = 'tiles' if revision is None else 'local_tiles'
        pv5 = current_pv5
        kr_v8_selected = candidate_model == KR_V8_ID if candidate_model is not None else kr_v8_boot_model
        heading = kr_v8_selected and demand and (pv5 or is_pv5(params.get('CarParams')))
        if candidate_model != live_map_model or heading != kr_v8_map_heading:
          next_render = 0.
        live_map_model, kr_v8_map_heading = candidate_model, heading
        demand_checked = now + 1.
      use_vehicle_route = vehicle_paired and pv5 and not position.held and sm.valid['navRoute']
      if vehicle_claimed:
        fresh_tbt = fresh_tbt and bool(vehicle_instruction_deadline(instruction, now))
      has_route = use_vehicle_route if vehicle_claimed else tracker is not None
      ready = demand and has_route and gps is not None and fresh_tbt
      if not (ready and use_vehicle_route):
        vehicle_route.reset()
      elif not was_ready:
        next_render = 0.
      if now >= next_render or (was_ready and not ready):
        started, cpu_started = time.monotonic(), time.process_time()
        image.fill(0)
        valid = False
        reason = 'idle' if not demand else 'route' if not has_route else 'position' if gps is None else 'instruction' if not fresh_tbt else tile_reason
        try:
          if ready and now >= retry_at:
            tile_reason = 'tiles' if basemap_revision is None else 'local_tiles'
            reason = tile_reason
            if renderer is None:
              if mapbox_token:
                archive = MapboxTiles(mapbox_token, pv5=pv5)
              elif basemap_revision is not None:
                archive = open_local_basemap(PV5_BASEMAP_PATH, basemap_revision)
              else:
                archive = PMTiles(RemoteTiles())
              archive_created = now
              renderer = MapRenderer(archive)
            render_route, pose = route, None
            if use_vehicle_route:
              matched = vehicle_route.synthesize(gps, instruction, renderer, now)
              if matched is not None:
                render_route, pose = matched
            else:
              pose = tracker.update_pose(gps.longitude, gps.latitude, gps.speed * (now - gps.time))
            if pose is not None and kr_v8_map_heading:
              lon, lat, tangent = pose
              bearing = gps.bearing if gps.speed >= 3.0 else tangent
              if use_vehicle_route:
                # The OEM synthesizer already matched the route. Keep its progress independent.
                aligned = RouteTracker(render_route)
                center = aligned.project(lon, lat)
              else:
                aligned, center = tracker, tracker.center
              pose = (lon, lat, bearing)
              render_route = aligned.aligned_window(center, bearing)
            # Fetch only the current view; do not prefetch a whole country/route.
            if pose is not None:
              lon, lat, bearing = pose
            result = renderer.render(Position(lat, lon, bearing), render_route) if pose is not None else None
            valid = result is not None and result.valid
            reason = 'ready' if valid else 'route_position' if pose is None else tile_reason
            if use_vehicle_route and pose is None and vehicle_route.last_failure == 'tiles':
              reason = tile_reason
            if valid:
              map_failures = 0
              image = result.image
        except MapboxTransientError as exc:
          map_failures += 1
          delay, reset = map_retry_policy(exc, map_failures)
          cloudlog.warning(f'mapsd: Mapbox tiles unavailable; retry in {delay:.0f} seconds')
          if reset:
            if archive is not None:
              archive.close()
            archive = renderer = None
            vehicle_route.reset()
          retry_at = time.monotonic() + delay
        except (OSError, ValueError, RuntimeError) as e:
          map_failures = 0
          if isinstance(e, OfficialTilesAccessDenied):
            reason = tile_reason = 'tiles_access_denied'
            cloudlog.warning('mapsd: official map tiles access denied; retry in 30 seconds')
          elif basemap_revision is not None:
            cloudlog.warning('mapsd: local PV5 basemap unavailable; retry in 30 seconds')
          else:
            cloudlog.warning('mapsd: map unavailable; retry in 30 seconds')
          if archive is not None:
            archive.close()
          archive = renderer = None
          vehicle_route.reset()
          retry_at = time.monotonic() + 30.
        finished = time.monotonic()
        if use_vehicle_route and not vehicle_instruction_deadline(instruction, finished):
          image.fill(0)
          valid = False
          reason = 'instruction'
        if finished - started >= .5:
          image.fill(0)
          valid = False
          reason = 'slow'
        cpu = time.process_time() - cpu_started
        next_render = finished + (render_interval(cpu) if valid else max(1., render_interval(cpu)))
        # Timestamp at render START prevents a slow tile request looking fresh.
        map_frame = live_map_frame_id(rk.frame, kr_v8_map_heading) if live_map_model is not None else rk.frame
        server.send(VisionStreamType.VISION_STREAM_MAP, image.tobytes(), map_frame,
                    0 if vehicle_claimed and not valid else route_id, int(started * 1e9))
        if preview_demand and finished >= next_preview:
          write_preview(image, reason=reason)
          next_preview = finished + .5
        if diagnostics.enabled:
          map_source = 'mapbox' if mapbox_token else 'local' if basemap_revision is not None else 'official'
          diagnostics.record(render_ms=(finished - started) * 1000, cpu_ms=cpu * 1000,
                             context={'map_valid': valid, 'route_points': len(route), 'interval': render_interval(cpu),
                                      'parked_position_hold': position.held, 'map_source': map_source,
                                      'synth_failure': vehicle_route.last_failure if use_vehicle_route else None})
      was_ready = ready
      rk.keep_time()
  finally:
    if archive is not None:
      archive.close()


if __name__ == '__main__':
  main()
