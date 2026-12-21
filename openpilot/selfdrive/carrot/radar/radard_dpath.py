#!/usr/bin/env python3
"""Independent RadarD using vision primary matching and physical dPath leadTwo."""

from __future__ import annotations

import math
import os
import time
from typing import Any

from openpilot.cereal import car, log, messaging
from openpilot.common.params import Params
from openpilot.common.realtime import Priority, config_realtime_process
from openpilot.common.runtime_diagnostics import RuntimeDiagnostics
from openpilot.selfdrive.carrot.radar_motion.native import BACKEND as MOTION_BACKEND
from openpilot.common.swaglog import cloudlog
from opendbc.car.hyundai.values import HyundaiExtFlags
from openpilot.selfdrive.carrot.radar import effective_radar_track_mode
from openpilot.selfdrive.carrot.radar.pv5_cutin_candidates import pv5_cutin_candidates
from openpilot.selfdrive.carrot.radar_motion.coordinates import device_yaw_to_radar
from openpilot.selfdrive.carrot.radar_motion.timing import front_radar_distance_delay_s
from openpilot.selfdrive.carrot.radar_motion import (
  DPathRadarController,
)


CORNER_RADAR_FLAGS = int(
  HyundaiExtFlags.CORNER_RADAR_OBJECTS_235
  | HyundaiExtFlags.CORNER_RADAR_OBJECTS_180
  | HyundaiExtFlags.CORNER_RADAR_OBJECTS_430
)
PRODUCTION_CUT_IN_SENSITIVITY = 3
EMPTY_LEAD = {
  "dRel": 0.0,
  "yRel": 0.0,
  "vRel": 0.0,
  "aRel": 0.0,
  "vLead": 0.0,
  "aLead": 0.0,
  "dPath": 0.0,
  "vLat": 0.0,
  "vLeadK": 0.0,
  "aLeadK": 0.0,
  "fcw": False,
  "status": False,
  "aLeadTau": 0.0,
  "modelProb": 0.0,
  "radar": False,
  "radarTrackId": -1,
  "jLead": 0.0,
  "score": 0.0,
  "cutOutTime": 0.0,
  "cutOutConfidence": 0.0,
}


def empty_lead() -> dict[str, Any]:
  return EMPTY_LEAD.copy()


def corner_radar_enabled(CP: car.CarParams, enable_corner_radar: int) -> bool:
  return (
    CP.brand == "hyundai"
    and enable_corner_radar > 0
    and bool(int(CP.extFlags) & CORNER_RADAR_FLAGS)
  )


def bosch_radar_tracks_active(CP: car.CarParams, enable_radar_tracks: int) -> bool:
  """Cars whose liveTracks cadence comes from RadarInterface's frame counter.

  This is the same condition that builds the Hyundai Bosch provider in
  opendbc hyundai/radar_interface.py, so it selects exactly the configurations
  whose liveTracks publication is gated on `self.frame % 5 == 0` inside
  radarcan's exact 100 Hz card-batch stream instead of a radar CAN trigger.
  """
  return (
    CP.brand == "hyundai"
    and bool(int(CP.extFlags) & int(HyundaiExtFlags.BOSCH_RADAR))
    and enable_radar_tracks > 0
  )


def _yaw_rate(live_pose: Any) -> float:
  angular_velocity = getattr(live_pose, "angularVelocityDevice", None)
  if (
    angular_velocity is not None
    and bool(getattr(angular_velocity, "valid", False))
    and bool(getattr(live_pose, "inputsOK", False))
    and bool(getattr(live_pose, "sensorsOK", False))
  ):
    value = float(getattr(angular_velocity, "z", 0.0))
    return device_yaw_to_radar(value)
  return 0.0


def _model_measurement_time_s(sm: messaging.SubMaster) -> float:
  """Use the camera exposure time, not model publication time."""
  timestamp_eof_ns = int(getattr(sm["modelV2"], "timestampEof", 0))
  model_log_ns = int(sm.logMonoTime["modelV2"])
  return float(timestamp_eof_ns if timestamp_eof_ns > 0 else model_log_ns) * 1e-9


class DPathRadarD:
  """Own and publish radarState without importing controls.radard."""

  def __init__(self, CP: car.CarParams) -> None:
    params = Params()
    self.is_pv5 = CP.brand == "hyundai" and CP.carFingerprint == "KIA_PV5"
    self.candidate_clock = None if "REPLAY" in os.environ else time.monotonic_ns
    enable_radar_tracks = effective_radar_track_mode(
      CP.brand,
      CP.radarUnavailable,
      params.get_int("EnableRadarTracks"),
    )
    self.controller = DPathRadarController(
      check_lead_pair=(self.is_pv5 and not CP.notCar and not CP.passive and CP.openpilotLongitudinalControl
                       and params.get_bool("Pv5CutInAccelHold")),
      prefer_corner_radar=corner_radar_enabled(
        CP,
        params.get_int("EnableCornerRadar"),
      ),
      enable_radar_tracks=enable_radar_tracks,
      cut_in_sensitivity=PRODUCTION_CUT_IN_SENSITIVITY,
      front_radar_measurement_delay_s=front_radar_distance_delay_s(CP),
      production_live_tracks=True,
      pv5_refinements=self.is_pv5,
      enable_vision_transition=self.is_pv5,
    )
    self.radar_state = log.RadarState.new_message()
    self.radar_state_valid = False

  def update(self, sm: messaging.SubMaster, rr: car.RadarData) -> None:
    self.radar_state_valid = sm.all_checks()
    # Cap'n Proto arenas cannot reclaim replaced lists/structs. Keeping this
    # builder across frames retains old allocations for the whole drive, even
    # though publish() copies only the currently reachable data.
    self.radar_state = log.RadarState.new_message()
    self.radar_state.mdMonoTime = sm.logMonoTime["modelV2"]
    self.radar_state.carStateMonoTime = sm.logMonoTime["carState"]
    self.radar_state.radarErrors = rr.errors

    model_time_s = _model_measurement_time_s(sm)
    radar_time_s = float(sm.logMonoTime["liveTracks"]) * 1e-9
    time_s = (
      model_time_s
      if model_time_s > 0.0
      else 1e-9 * max(sm.logMonoTime.values())
    )
    radar_points = rr.points
    car_state = sm["carState"]
    output = self.controller.update(
      time_s=time_s,
      v_ego=float(car_state.vEgo),
      radar_points=radar_points,
      model=sm["modelV2"],
      yaw_rate_rad_s=_yaw_rate(sm["livePose"]),
      radar_to_model_time_s=model_time_s - radar_time_s,
    )
    self.radar_state.leadOne = output.lead_one or empty_lead()
    self.radar_state.leadTwo = output.lead_two or empty_lead()
    self.radar_state.leadLeft = output.lead_left or empty_lead()
    self.radar_state.leadRight = output.lead_right or empty_lead()
    self.radar_state.leadsLeft = output.leads_left
    self.radar_state.leadsCenter = output.leads_center
    self.radar_state.leadsRight = output.leads_right
    self.radar_state.leadsCutIn = output.leads_cutin
    self.radar_state.leadCutInRisk = output.lead_cutin_risk or empty_lead()
    self.radar_state.leadsLeft2 = output.leads_left2
    self.radar_state.leadsRight2 = output.leads_right2
    if (self.is_pv5 and self.radar_state_valid
        and not (rr.errors.canError or rr.errors.radarFault or rr.errors.wrongConfig or rr.errors.radarUnavailableTemporary)):
      model_ns = sm.logMonoTime["modelV2"]
      radar_ns = sm.logMonoTime["liveTracks"]
      car_ns = sm.logMonoTime["carState"]
      latest_ns = max(model_ns, radar_ns, car_ns)
      # Current boot time handles queued frames after a process delay. Replay
      # uses the recorded stream clock instead of the playback machine's clock.
      decision_ns = latest_ns if self.candidate_clock is None else self.candidate_clock()
      if 0 < min(model_ns, radar_ns, car_ns) and latest_ns <= decision_ns:
        if (output.pv5_lead_ambiguous and decision_ns - min(model_ns, radar_ns, car_ns) <= 150_000_000
            and sm["livePose"].angularVelocityDevice.valid and sm["livePose"].inputsOK and sm["livePose"].sensorsOK
            and math.isfinite(sm["livePose"].angularVelocityDevice.z)
            and 0 <= decision_ns - sm.logMonoTime["livePose"] <= 150_000_000):
          self.radar_state.pv5LeadAmbiguous = True
        candidates = pv5_cutin_candidates(radar_points, car_state, car_ns, radar_ns, decision_ns, output, rr.pv5FrontScanMonoTime)
        if candidates:
          self.radar_state.pv5CutInCandidates = candidates
    scan_ns = rr.pv5FrontScanMonoTime
    if (scan_ns and self.radar_state_valid and output.pv5_lane_radar_blocked is not None
        and 0 < sm["modelV2"].timestampEof and abs(sm["modelV2"].timestampEof - scan_ns) <= 150_000_000
        and not (rr.errors.canError or rr.errors.radarFault or rr.errors.wrongConfig or rr.errors.radarUnavailableTemporary)):
      self.radar_state.pv5FrontScanMonoTime = scan_ns
      self.radar_state.pv5LeftLaneRadarBlocked, self.radar_state.pv5RightLaneRadarBlocked = output.pv5_lane_radar_blocked
      self.radar_state.pv5LeftLaneRadarOccupied, self.radar_state.pv5RightLaneRadarOccupied = output.pv5_lane_radar_occupied

  def publish(self, pm: messaging.PubMaster) -> None:
    radar_msg = messaging.new_message("radarState")
    radar_msg.valid = self.radar_state_valid
    radar_msg.radarState = self.radar_state
    pm.send("radarState", radar_msg)


def main() -> None:
  # Group the 20 Hz radarcan -> radard_dpath -> plannerd pipeline on CPU 4
  # to reduce contention with the 100 Hz card loop on CPU 5.
  config_realtime_process(4, Priority.CTRL_LOW)

  cloudlog.info("dPath radard is waiting for CarParams")
  CP = messaging.log_from_bytes(
    Params().get("CarParams", block=True),
    car.CarParams,
  )
  cloudlog.info("dPath radard got CarParams")

  # Hyundai Bosch publishes liveTracks on RadarInterface's 20 Hz frame counter,
  # driven by card's exact batches and independent of modelV2. A conflated read
  # once per modelV2 wake therefore aliases 2:1 whenever the two 20 Hz clocks
  # drift onto the same boundary, and the conflated queue discards the second
  # record. Waking on liveTracks as well keeps the observed cadence equal to the
  # publication cadence.
  # Its 11.2 Hz lower bound is unchanged, and every other car keeps the single poll.
  poll: str | list[str] = "modelV2"
  if bosch_radar_tracks_active(CP, effective_radar_track_mode(
      CP.brand, CP.radarUnavailable, Params().get_int("EnableRadarTracks"))):
    poll = ["modelV2", "liveTracks"]

  sm = messaging.SubMaster(
    ["modelV2", "carState", "liveTracks", "livePose"],
    poll=poll,
    ignore_alive=["livePose"],
    ignore_valid=["livePose"],
  )
  pm = messaging.PubMaster(["radarState"])
  radar = DPathRadarD(CP)
  diagnostics = RuntimeDiagnostics('radard', cloudlog.event)

  while True:
    sm.update()
    if sm.updated["modelV2"]:
      if diagnostics.enabled:
        start, cpu_start = time.monotonic(), time.thread_time()
      radar.update(sm, sm["liveTracks"])
      radar.publish(pm)
      if diagnostics.enabled:
        diagnostics.record(context={'motion_backend': MOTION_BACKEND}, work_ms=(time.monotonic() - start) * 1000,
                           thread_cpu_ms=(time.thread_time() - cpu_start) * 1000,
                           model_age_ms=(start - sm.logMonoTime['modelV2'] * 1e-9) * 1000,
                           tracks_age_ms=(start - sm.logMonoTime['liveTracks'] * 1e-9) * 1000)


if __name__ == "__main__":
  main()
