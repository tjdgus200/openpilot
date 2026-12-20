#!/usr/bin/env python3
"""Carrot's shared CPU map renderer; model, Web and USB reuse the same image."""
import os
import time

import numpy as np

from openpilot.selfdrive.navigation.helpers import ParkedPosition
from openpilot.selfdrive.navigation.jetlink_demand import jetlink_map_demand
from openpilot.selfdrive.navigation.local_tiles import PV5_BASEMAP_PATH, is_pv5, local_revision, open_local_basemap
from openpilot.selfdrive.navigation.pmtiles import PMTiles
from openpilot.selfdrive.navigation.preview import write_preview, preview_fresh, WEB_DEMAND_PATH
from openpilot.selfdrive.navigation.renderer import SIZE, MapRenderer, Position
from openpilot.selfdrive.navigation.route import RouteTracker, route_coordinates
from openpilot.selfdrive.navigation.source import vehicle_instruction_deadline, vehicle_route_status
from openpilot.selfdrive.navigation.vehicle_navi_route import VehicleNaviRouteSynthesizer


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


def main():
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
  was_ready = False
  route_id = 0
  pv5 = False
  vehicle_route = VehicleNaviRouteSynthesizer()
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
        token, revision, current_pv5 = map_provider_settings(params, demand, vehicle_claimed)
        if (token != mapbox_token or revision != basemap_revision or (token and current_pv5 != pv5) or
            (archive is not None and now - archive_created >= 3600)):
          if archive is not None:
            archive.close()
          archive = renderer = None
          vehicle_route.reset()
          retry_at = next_render = 0.
          mapbox_token = token
          basemap_revision = revision
          tile_reason = 'tiles' if revision is None else 'local_tiles'
        pv5 = current_pv5
        # KR v8 boot selection is immutable for this process; do not poll or
        # read unregistered map-heading parameters in the render loop.
        kr_v8_map_heading = kr_v8_boot_model and demand and (pv5 or is_pv5(params.get('CarParams')))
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
              image = result.image
        except (OSError, ValueError, RuntimeError) as e:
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
        server.send(VisionStreamType.VISION_STREAM_MAP, image.tobytes(), rk.frame,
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
