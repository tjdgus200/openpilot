#!/usr/bin/env python3
import time

from openpilot.cereal import car
from openpilot.common.params import Params
from openpilot.common.realtime import Priority, config_realtime_process
from openpilot.common.swaglog import cloudlog
from openpilot.common.runtime_diagnostics import RuntimeDiagnostics
from openpilot.selfdrive.controls.lib.ldw import LaneDepartureWarning
from openpilot.selfdrive.controls.lib.longitudinal_planner import LongitudinalPlanner
from openpilot.selfdrive.controls.lib.longitudinal_mode import read_longitudinal_mode
from openpilot.selfdrive.controls.lib.longitudinal_fast_radar import (
  FastRadarOverlay,
  RadarStateOverride,
)
from openpilot.selfdrive.controls.lib.longitudinal_stopping_lead import StoppingLeadFilter
from openpilot.selfdrive.controls.lib.lateral_planner import LateralPlanner
import openpilot.cereal.messaging as messaging
from openpilot.selfdrive.carrot.carrot_functions import CarrotPlanner
from openpilot.selfdrive.carrot.lead_entry import preview_vehicle
from openpilot.selfdrive.carrot.radar import effective_radar_track_mode
from openpilot.selfdrive.carrot.radar_motion.timing import front_radar_distance_delay_s


LIVE_TRACKS_FALLBACK_TIMEOUT_S = 0.10
MIN_LONGITUDINAL_PLAN_INTERVAL_NS = 25_000_000


def main():
  # Keep planning off camera/model cores and away from card's FIFO53 on core5.
  # Planner and radarcan share core4/FIFO51; controlsd/selfdrived use core6.
  config_realtime_process(4, Priority.CTRL_LOW)

  cloudlog.info("plannerd is waiting for CarParams")
  params = Params()
  CP = messaging.log_from_bytes(params.get("CarParams", block=True), car.CarParams)
  cloudlog.info("plannerd got CarParams: %s", CP.brand)

  # Keep Hyundai's existing radar-triggered fast path. Other brands can publish
  # radar at a different rate (VW MEB: 25 Hz), while the planner integrates at
  # DT_MDL = 50 ms. Preserve their original modelV2 clock independently of which
  # radar source supplies the lead observations.
  radar_track_mode = effective_radar_track_mode(
    CP.brand,
    CP.radarUnavailable,
    params.get_int("EnableRadarTracks"),
  )
  live_tracks_longitudinal = CP.brand == "hyundai" and radar_track_mode >= 1

  ldw = LaneDepartureWarning()
  longitudinal_planner = LongitudinalPlanner(CP)
  lateral_planner = LateralPlanner(CP, debug=False)
  longitudinal_planner.control_mode = read_longitudinal_mode(CP, params)
  if longitudinal_planner.control_mode == 4:
    from openpilot.selfdrive.controls.lib.pv5_far_radar import create_far_radar
    # Mode 4 owns this one radar option. Do not inherit saved DEC selectors.
    longitudinal_planner.longitudinal_assist = None
    longitudinal_planner.far_radar = create_far_radar(CP, params, plus=True)
    if longitudinal_planner.far_radar is not None:
      from openpilot.selfdrive.controls.lib.pv5_gap import GapFollower, load_profile
      from openpilot.selfdrive.controls.lib.pv5_stationary import StationaryLead
      longitudinal_planner.stationary_lead = StationaryLead()
      profile = load_profile()
      if profile is not None:
        longitudinal_planner.gap_follower = GapFollower(profile)
  if longitudinal_planner.control_mode == 2:
    from openpilot.selfdrive.controls.lib.lead_fusion import LeadLimit
    longitudinal_planner.lead_fusion = LeadLimit(CP)
  fast_radar = FastRadarOverlay(
    front_radar_delay_s=front_radar_distance_delay_s(CP),
  )
  stopping_lead_filter = StoppingLeadFilter()

  pm = messaging.PubMaster(['longitudinalPlan', 'driverAssistance', 'lateralPlan'])
  # One process owns both planners to avoid another ~100 MB Python runtime.
  # Hyundai's two inputs wake this serial loop independently; no MPC overlaps.
  sm = messaging.SubMaster(
    ['carControl', 'carState', 'controlsState', 'liveParameters', 'radarState',
     'liveTracks', 'modelV2', 'selfdriveState', 'carrotMan', 'carrotNavi', 'livePose'],
    poll=(['modelV2', 'liveTracks'] if live_tracks_longitudinal else 'modelV2'),
    ignore_avg_freq=['radarState'],
  )
  carrot = CarrotPlanner(pv5_signal_notice=preview_vehicle(CP))
  model_frame = 0
  last_longitudinal_trigger_mono_ns = 0
  diagnostics = RuntimeDiagnostics('plannerd', cloudlog.event)
  if diagnostics.enabled:
    from openpilot.selfdrive.carrot.signal_model_shadow import for_diagnostics
    signal_shadow = for_diagnostics(CP, cloudlog.event)

  while True:
    if diagnostics.enabled:
      wait_start = time.monotonic()
    sm.update()
    if diagnostics.enabled:
      loop_start, cpu_start = time.monotonic(), time.thread_time()
      timings = {'poll_ms': (loop_start - wait_start) * 1000}

    if longitudinal_planner.lead_fusion is not None and sm.updated['modelV2']:
      longitudinal_planner.lead_fusion.remember(sm)

    if sm.updated['radarState']:
      fast_radar.observe_radar_state(
        sm['radarState'],
        sm.logMonoTime['radarState'],
        sm.valid['radarState'] and sm.alive['radarState'],
      )

    # For a stably selected physical lead in normal radar ACC, liveTracks is
    # the longitudinal clock. Vision-only, experimental, Carrot blended, and
    # radarless/SCC-only operation retain the newest modelV2 clock.
    live_tracks_recent = (
      sm.seen['liveTracks']
      and time.monotonic() - sm.recv_time['liveTracks'] <= LIVE_TRACKS_FALLBACK_TIMEOUT_S
    )
    use_live_tracks_trigger = (
      live_tracks_longitudinal
      and not sm['selfdriveState'].experimentalMode
      and getattr(carrot, 'mode', 'acc') == 'acc'
      and live_tracks_recent
      and sm.valid['radarState']
      and sm.alive['radarState']
      and fast_radar.lead_one_ready(sm['radarState'])
    )
    planning_trigger = 'liveTracks' if use_live_tracks_trigger else 'modelV2'
    trigger_mono_ns = sm.logMonoTime[planning_trigger]
    trigger_interval_ok = (
      last_longitudinal_trigger_mono_ns == 0
      or trigger_mono_ns - last_longitudinal_trigger_mono_ns >= MIN_LONGITUDINAL_PLAN_INTERVAL_NS
    )
    run_longitudinal = sm.updated[planning_trigger] and trigger_interval_ok

    if run_longitudinal and sm.seen['modelV2']:
      # Bound unexpected replay/recovery bursts without filtering either
      # service's normal 20 Hz cadence.
      last_longitudinal_trigger_mono_ns = trigger_mono_ns
      planner_start = time.monotonic()
      if longitudinal_planner.lead_fusion is not None:
        longitudinal_planner.lead_fusion.update(sm, time.monotonic_ns())

      if use_live_tracks_trigger:
        fast_radar_start = time.monotonic()
        fast_result = fast_radar.build(
          sm['radarState'],
          sm['liveTracks'],
          sm['carState'].vEgo,
          sm.logMonoTime['radarState'],
          sm.logMonoTime['liveTracks'],
          radar_state_valid=sm.valid['radarState'] and sm.alive['radarState'],
          live_tracks_valid=sm.valid['liveTracks'] and sm.alive['liveTracks'],
        )
        fast_radar_execution_time = time.monotonic() - fast_radar_start
        planner_sm = RadarStateOverride(sm, fast_result.radar_state)
      else:
        fast_result = None
        fast_radar_execution_time = 0.0
        planner_sm = sm

      # Apply after the fast overlay, which reconstructs vLead from vEgo+vRel.
      # Conditioning every ACC input path also covers model-clock fallbacks.
      stopping_radar_state = stopping_lead_filter.update(
        planner_sm['radarState'],
        stopping=(
          CP.openpilotLongitudinalControl
          and sm['controlsState'].longControlState == car.CarControl.Actuators.LongControlState.stopping
          and not sm['selfdriveState'].experimentalMode
          and getattr(carrot, 'mode', 'acc') == 'acc'
          and not sm['carState'].gasPressed
        ),
        v_ego=sm['carState'].vEgo,
        mono_time_ns=sm.logMonoTime['liveTracks' if fast_result is not None and fast_result.lead_mask else 'radarState'],
        valid=(
          sm.valid['radarState'] and sm.alive['radarState']
          and sm.valid['carState'] and sm.alive['carState']
          and (not use_live_tracks_trigger or (sm.valid['liveTracks'] and sm.alive['liveTracks']))
        ),
      )
      planner_sm = RadarStateOverride(planner_sm, stopping_radar_state)

      if longitudinal_planner.control_mode in (4, 5):
        longitudinal_planner.departed_track = stopping_lead_filter.departed_track
      longitudinal_planner.update(planner_sm, carrot)
      planner_execution_time = time.monotonic() - planner_start
      longitudinal_planner.publish(
        planner_sm,
        pm,
        carrot,
        planner_execution_time=planner_execution_time,
        live_tracks_mono_time=(sm.logMonoTime['liveTracks'] if sm.seen['liveTracks'] else 0),
        fast_lead_mask=(fast_result.lead_mask if fast_result is not None else 0),
        fast_lead_track_id=(fast_result.lead_one_track_id if fast_result is not None else -1),
        planning_trigger=planning_trigger,
        fast_radar_execution_time=fast_radar_execution_time,
        fast_lead_reason=(fast_result.lead_one_reason if fast_result is not None else 'inactive'),
      )
      if diagnostics.enabled:
        timings['longitudinal_ms'] = (time.monotonic() - planner_start) * 1000

    if sm.updated['modelV2']:
      if diagnostics.enabled:
        lateral_start = time.monotonic()
        timings['model_age_at_lateral_ms'] = (lateral_start - sm.logMonoTime['modelV2'] * 1e-9) * 1000
      model_frame += 1
      lateral_planner.update(sm, carrot)
      lateral_planner.publish(sm, pm, carrot)

      ldw.update(model_frame, sm['modelV2'], sm['carState'], sm['carControl'])
      msg = messaging.new_message('driverAssistance')
      msg.valid = sm.all_checks(['carState', 'carControl', 'modelV2', 'liveParameters'])
      msg.driverAssistance.leftLaneDeparture = ldw.left
      msg.driverAssistance.rightLaneDeparture = ldw.right
      pm.send('driverAssistance', msg)
      if diagnostics.enabled:
        timings['lateral_and_assistance_ms'] = (time.monotonic() - lateral_start) * 1000

    if diagnostics.enabled:
      # Both plans and the driver-assistance message take priority over diagnostic work.
      if signal_shadow is not None and run_longitudinal and sm.seen['modelV2']:
        signal_shadow.record(planner_sm, carrot, longitudinal_planner.output_a_target, longitudinal_planner.output_should_stop)
      diagnostics.record(
        context={'planning_trigger': planning_trigger, 'model_frame_id': int(sm['modelV2'].frameId)},
        work_ms=(time.monotonic() - loop_start) * 1000, thread_cpu_ms=(time.thread_time() - cpu_start) * 1000,
        model_updated=int(sm.updated['modelV2']), longitudinal_run=int(run_longitudinal and sm.seen['modelV2']), **timings,
      )


if __name__ == "__main__":
  main()
