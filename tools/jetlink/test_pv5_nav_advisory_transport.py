"""End-to-end display-only PV5 OEM advisory transport checks."""
import base64
import json
from pathlib import Path
import sys

import pytest


ROOT = Path(__file__).resolve().parents[2]
CLUSTER_DIR = ROOT / "openpilot" / "selfdrive" / "carrot" / "cluster"
sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(CLUSTER_DIR))

import hud
import hud_protocol
import cluster_live
from cluster_live import OpenpilotLiveSource, standby_state
from openpilot.cereal import log
from openpilot.common.pv5_nav_advisory import RoadEdgeEstimateStability


def _event(name, stamp, fields):
  return log.Event.new_message(logMonoTime=stamp, valid=True, **{name: fields}).to_bytes()


def test_usb_snapshot_to_cluster_nav_advisory_preserves_source_time(tmp_path, monkeypatch):
  packet_path = tmp_path / "hud.packet"
  monkeypatch.setattr(hud_protocol, "HUD_PACKET", packet_path)
  clock = [100.0]
  monkeypatch.setattr(hud_protocol.time, "monotonic", lambda: clock[0])
  monkeypatch.setattr(hud_protocol, "_cached_snapshot", None)
  monkeypatch.setattr(hud_protocol, "_snapshot_signature", None)
  monkeypatch.setattr(hud_protocol, "_next_snapshot_read", 0.0)
  monkeypatch.setattr(hud_protocol, "_event_snapshot", None)
  monkeypatch.setattr(hud_protocol, "_event_bytes", {})
  monkeypatch.setattr(hud, "read_snapshot", hud_protocol.read_snapshot)
  monkeypatch.setattr(cluster_live, "driving_notice_events", lambda *_: ())
  monkeypatch.setattr(cluster_live, "lead_brake_sample", lambda *_: None)

  services = ("carState", "carParams", "deviceState", "modelV2")
  remote = hud.RemoteSubMaster(services)
  source = object.__new__(OpenpilotLiveSource)
  source.sm = remote
  source._max_lateral_accel = 3.0
  source._energy_gauge_label = "fuel"
  source._carrot_navi_media = None
  source._current_carrot_navi = lambda _now: None
  source._live_cluster_alert = lambda *_: None
  source._pv5_edge_stability = RoadEdgeEstimateStability()

  def publish(sent, source_stamp, car_fields, *, include_car_event=True, model=None):
    clock[0] = sent
    events = {
      "carParams": _event("carParams", source_stamp, {"carFingerprint": "KIA_PV5", "notCar": False}),
      "deviceState": _event("deviceState", source_stamp, {"started": True, "startedMonoTime": source_stamp}),
    }
    if include_car_event:
      events["carState"] = _event("carState", source_stamp, car_fields)
    if model is not None:
      events["modelV2"] = _event("modelV2", source_stamp, model)
    record = {
      "version": 1, "sent": sent, "params": {},
      "events": {name: base64.b64encode(raw).decode() for name, raw in events.items()},
      "valid": dict.fromkeys(services, True), "alive": dict.fromkeys(services, True),
      "received": dict.fromkeys(services, sent), "mono": dict.fromkeys(services, source_stamp),
      "source_can_offset_ns": 0,
    }
    packet_path.write_bytes(hud_protocol.HEADER.pack(sent) + hud_protocol.encode_snapshot(record))
    hud_protocol._cached_snapshot = None
    hud_protocol._snapshot_signature = None
    hud_protocol._next_snapshot_read = 0.0
    remote.update()
    return source._with_live_hud_state(standby_state())

  healthy = {"canValid": True, "canTimeout": False}
  first_stamp = 100_000_000_000

  # A pre-advisory producer (older CarState schema) decodes with default-invalid fields.
  old_schema = publish(100.0, first_stamp, healthy)
  assert old_schema.pv5_map_lane_count is None
  assert old_schema.pv5_tbt_turn_label is None

  # Full CarState advisory fields survive cereal -> USB snapshot -> RemoteSubMaster -> cluster state.
  source_stamp = 101_000_000_000
  current = publish(101.0, source_stamp, {
    **healthy,
    "pv5VehicleMapLaneCountCode": 4,
    "pv5VehicleMapLaneCountValid": True,
    "pv5VehicleMapLaneCountMonoTime": source_stamp,
    "pv5VehicleTbtTurnInfo": 2,
    "pv5VehicleTbtDistanceM": 400.0,
    "pv5VehicleTbtIcon": 0x43,
    "pv5VehicleTbtValid": True,
    "pv5VehicleTbtMonoTime": source_stamp,
  })
  assert current.pv5_map_lane_count == 4
  assert current.pv5_tbt_turn_label == "우회전"
  assert current.pv5_tbt_distance_m == 400.0

  # Re-send a fresh USB envelope with the same CarState generation. Arrival time
  # advances, but the cached source CAN stamps do not; TBT expires at 3s.
  clock[0] = 104.1
  repeated = publish(104.1, source_stamp, {}, include_car_event=False)
  assert repeated.pv5_map_lane_count == 4
  assert repeated.pv5_tbt_turn_label is None
  assert repeated.pv5_tbt_distance_m is None

  # The same repeated snapshot cannot extend the 10s map-count lifetime either.
  clock[0] = 111.1
  expired = publish(111.1, source_stamp, {}, include_car_event=False)
  assert expired.pv5_map_lane_count is None
  assert expired.pv5_tbt_turn_label is None

  # The new count and actual model geometry must arrive on the same live path.
  def line(y):
    return {"x": list(range(12)), "y": [y] * 12}

  md = {"laneLineProbs": [.9, .95, .95, .9], "laneLineStds": [.12] * 4,
        "laneLines": [line(y) for y in (-5.25, -1.75, 1.75, 5.25)],
        "roadEdges": [line(-5.75), line(9.25)], "roadEdgeStds": [.2, .2]}
  for i in range(9):
    stamp = 120_000_000_000 + i * 125_000_000
    current = publish(stamp / 1e9, stamp, {
      **healthy, "gearShifter": "drive", "vEgo": 16.,
      "pv5VehicleMapLaneCountCode": 4, "pv5VehicleMapLaneCountValid": True,
      "pv5VehicleMapLaneCountMonoTime": stamp, "pv5CameraLineCountCandidate": 4,
      "pv5CameraLineCountMonoTime": stamp,
    }, model=md)
  assert current.pv5_estimated_lane == 2
  repeated = publish(121.16, stamp, {}, include_car_event=False, model=md)
  assert repeated.pv5_estimated_lane is None
  assert repeated.pv5_map_lane_count == 4
