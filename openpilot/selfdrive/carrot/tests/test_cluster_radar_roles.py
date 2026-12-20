"""External HUD role attribution and source-age regression tests."""
from dataclasses import replace
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "cluster"))

from cluster_live import OpenpilotLiveSource, standby_state
from cluster_models import DetectedVehicle, RadarPoint
from cluster_radar_roles import HudTrackRoles
from cluster_route_replay import RouteLogParser, blend_frames, frame_to_state
from cluster_scene import build_cluster_scene
from openpilot.cereal import log

START = 10_000_000_000
MS = 1_000_000


def lead(track=32, **updates):
    return dict(status=True, radar=True, radarTrackId=track, dRel=9., yRel=-1., vRel=-5., vLead=12.,
                vLat=0., aLeadK=-2.4) | updates


def car(**updates):
    return SimpleNamespace(**(dict(canValid=True, canTimeout=False, gearShifter='drive', gasPressed=False) | updates))


def send(roles, service, stamp, **fields):
    event = log.Event.new_message(valid=True, logMonoTime=stamp)
    data = event.init(service)
    data.from_dict(fields)
    roles.observe(service, data, stamp)
    return event


def radar(roles, stamp, one=None, two=None, **fields):
    return send(roles, 'radarState', stamp, mdMonoTime=stamp - 6 * MS,
                leadOne=one if one is not None else lead(), leadTwo=two if two is not None else lead(35), **fields)


def plan(roles, stamp, radar_stamp, source='lead0', accel=-1.6, **fields):
    return send(roles, 'longitudinalPlan', stamp, deprecated={'radarStateMonoTime': radar_stamp},
                modelMonoTime=radar_stamp - 4 * MS, longitudinalPlanSource=source, aTarget=accel, **fields)


def evaluate(roles, now, **flags):
    return roles.evaluate(now, car(), now, **flags)


def followed(vehicles):
    return tuple((item.radar_track_id, item.label) for item in vehicles if item.followed)


def test_follow_join_survives_same_track_changing_lead_slot():
    roles = HudTrackRoles()
    radar(roles, START)
    plan(roles, START + 10 * MS, START)
    send(roles, 'carControl', START + 15 * MS, longActive=True)
    radar(roles, START + 50 * MS, one=lead(35), two=lead(32))
    assert followed(evaluate(roles, START + 70 * MS)[0]) == ((32, 'L2'),)
    radar(roles, START + 90 * MS, one=lead(35), two=lead(41))
    radar(roles, START + 100 * MS, one=lead(32), two=lead(35))
    assert not followed(evaluate(roles, START + 110 * MS)[0])


def test_missing_exact_reference_and_bad_fast_identity_remain_neutral():
    roles = HudTrackRoles()
    radar(roles, START)
    plan(roles, START + 15 * MS, START + 5 * MS)
    send(roles, 'carControl', START + 20 * MS, longActive=True)
    assert not followed(evaluate(roles, START + 25 * MS)[0])
    plan(roles, START + 35 * MS, START, fastLeadMask=1, fastLeadTrackId=35, liveTracksMonoTime=START + 10 * MS)
    send(roles, 'carControl', START + 40 * MS, longActive=True)
    assert not followed(evaluate(roles, START + 45 * MS)[0])
    plan(roles, START + 50 * MS, START, fastLeadMask=1, fastLeadTrackId=32, liveTracksMonoTime=START + 30 * MS)
    send(roles, 'carControl', START + 55 * MS, longActive=True)
    assert followed(evaluate(roles, START + 60 * MS)[0]) == ((32, 'L1'),)


def test_transport_reference_requires_same_observed_identity_on_later_packets():
    from openpilot.common.hud_radar_identity import RadarIdentityHistory, parsed_history

    upstream, receiver = HudTrackRoles(), HudTrackRoles()
    history = RadarIdentityHistory()
    ref = radar(upstream, START + 20 * MS)
    history.observe(ref)
    latest = radar(receiver, START + 60 * MS, one=lead(35), two=lead(32))
    history.observe(latest)
    plan(receiver, START + 30 * MS, START + 20 * MS)
    send(receiver, 'carControl', START + 65 * MS, longActive=True)
    assert not followed(evaluate(receiver, START + 70 * MS)[0])
    receiver.references = parsed_history(history.packet(START + 70 * MS, latest.logMonoTime))
    assert followed(evaluate(receiver, START + 70 * MS)[0]) == ((32, 'L2'),)
    first, last = receiver.references
    receiver.references = (first, (START + 40 * MS, 0, None, None), last)
    assert not followed(evaluate(receiver, START + 70 * MS)[0])


def test_explicit_fast_id_can_bind_a_missing_radar_packet():
    roles = HudTrackRoles()
    radar(roles, START + 45 * MS)
    plan(roles, START + 30 * MS, START + 5 * MS, fastLeadMask=1, fastLeadTrackId=32,
         liveTracksMonoTime=START + 25 * MS)
    send(roles, 'carControl', START + 50 * MS, longActive=True)
    assert followed(evaluate(roles, START + 55 * MS)[0]) == ((32, 'L1'),)


def test_replay_helpers_use_prior_control_and_radar_without_peeking_ahead():
    roles = HudTrackRoles()
    radar(roles, START)
    plan(roles, START + 5 * MS, START)
    send(roles, 'carControl', START + 10 * MS, longActive=True)
    radar(roles, START + 40 * MS, one=lead(38))
    plan(roles, START + 45 * MS, START + 40 * MS)
    send(roles, 'carControl', START + 50 * MS, longActive=False)
    assert followed(evaluate(roles, START + 35 * MS)[0]) == ((32, 'L1'),)
    assert not followed(evaluate(roles, START + 55 * MS)[0])


def test_vision_only_follow_is_same_packet_only():
    roles = HudTrackRoles()
    radar(roles, START, one=lead(radar=False, radarTrackId=-1))
    plan(roles, START + 10 * MS, START)
    send(roles, 'carControl', START + 15 * MS, longActive=True)
    assert followed(evaluate(roles, START + 20 * MS)[0]) == ((None, 'L1'),)
    radar(roles, START + 50 * MS, one=lead(radar=False, radarTrackId=-1))
    assert not followed(evaluate(roles, START + 65 * MS)[0])


def test_amber_tracks_async_applied_plan_and_clears_for_fresh_nonbraking_plan():
    roles = HudTrackRoles()
    braking = None
    for frame in range(9):
        turn = START + frame * 50 * MS
        radar(roles, turn)
        plan(roles, turn + 10 * MS, turn)
        send(roles, 'carControl', turn + 15 * MS, longActive=True)
        vehicles, braking, _ = evaluate(roles, turn + 20 * MS)
        assert followed(vehicles) == ((32, 'L1'),)
        # Planner publishes first. The next carControl has yet to consume this.
        radar(roles, turn + 35 * MS)
        plan(roles, turn + 42 * MS, turn + 35 * MS)
        assert followed(evaluate(roles, turn + 45 * MS)[0]) == ((32, 'L1'),)
    assert braking.track_id == 32
    assert braking.distance == 9.0
    t = START + 470 * MS
    radar(roles, t)
    plan(roles, t + 10 * MS, t, accel=-.1)
    send(roles, 'carControl', t + 15 * MS, longActive=True)
    vehicles, braking, _ = evaluate(roles, t + 20 * MS)
    assert followed(vehicles) == ((32, 'L1'),)
    assert braking is None


@pytest.mark.parametrize('signal', ('car', 'plan', 'control', 'radar', 'radar_fault'))
def test_interrupted_inputs_drop_follow_and_amber(signal):
    roles = HudTrackRoles()
    for frame in range(8):
        t = START + frame * 50 * MS
        radar(roles, t)
        plan(roles, t + 5 * MS, t)
        send(roles, 'carControl', t + 10 * MS, longActive=True)
        vehicles, braking, _ = evaluate(roles, t + 15 * MS)
    assert braking is not None
    now = t + 30 * MS
    if signal == 'car':
        result = roles.evaluate(now, car(), 0)
    elif signal == 'radar_fault':
        radar(roles, now - MS, radarErrors={'canError': True})
        result = evaluate(roles, now)
    else:
        result = evaluate(roles, now, **{f'{signal}_alive': False})
    assert not followed(result[0])
    assert result[1] is None
    assert not followed(evaluate(roles, now + 250 * MS)[0])


def test_cutin_roles_match_measurement():
    roles = HudTrackRoles()
    radar(roles, START, leadCutInRisk=lead(40, yRel=-1.0), leadsCutIn=[lead(41, yRel=-3.),
          lead(42, yRel=-4.)],
          pv5CutInCandidates=[dict(radarTrackId=43, sourceMonoTime=START, dRel=9., yRel=-3.5, vRel=-3.)])
    send(roles, 'liveTracks', START + 5 * MS, points=[
      dict(trackId=track, measured=True, dRel=9., yRel=-1., vRel=-3., radarSource='frontRadar',
           pv5InMyLane=2, pv5InMyLaneMonoTime=START) for track in (40, 41, 43)
    ])
    vehicles, _, _ = evaluate(roles, START + 10 * MS)
    assert {(v.radar_track_id, v.cut_in_stage) for v in vehicles if v.cut_in_stage} == {(40, 'risk'), (41, 'confirmed')}
    assert not any(v.cut_in_stage for v in evaluate(roles, START + 155 * MS)[0])


def test_vehicle_warning_requires_sustained_target_deceleration_and_closing():
    roles = HudTrackRoles()
    for i in range(3):
        t = START + i * 50 * MS
        radar(roles, t, two=lead(35, vRel=.5))
        plan(roles, t + 5 * MS, t)
        send(roles, 'carControl', t + 10 * MS, longActive=True)
        vehicles, _, _ = evaluate(roles, t + 15 * MS)
        assert vehicles[0].traffic_caution == ('critical' if i == 2 else '')
        assert vehicles[1].traffic_caution == ''
    radar(roles, t + 50 * MS, one=lead(dRel=-9.))
    assert not any(v.traffic_caution for v in evaluate(roles, t + 60 * MS)[0])


def test_a_repeated_radar_packet_does_not_confirm_a_critical_vehicle_warning():
    roles = HudTrackRoles()
    for i in range(5):
        t = START + i * 50 * MS
        radar(roles, t, one=lead(aLeadK=-1.5 if i < 3 else -2.4))
        plan(roles, t + 5 * MS, t)
        send(roles, 'carControl', t + 10 * MS, longActive=True)
        expected = '' if i < 2 else 'caution' if i < 4 else 'critical'
        assert evaluate(roles, t + 15 * MS)[0][0].traffic_caution == expected
        assert evaluate(roles, t + 20 * MS)[0][0].traffic_caution == expected


def test_replay_uses_raw_oem_bsd_and_joins_event_ids(monkeypatch):
    roles = HudTrackRoles()
    car_params = log.Event.new_message(valid=True, logMonoTime=START)
    car_params.init('carParams').from_dict(dict(brand='hyundai', carFingerprint='KIA_PV5', notCar=False))
    input_events = [
        car_params, radar(roles, START),
        plan(roles, START + 5 * MS, START),
        send(roles, 'carControl', START + 10 * MS, longActive=True),
    ]
    for delay, raw in ((15, True), (400, True), (450, False)):
        msg = log.Event.new_message(valid=True, logMonoTime=START + delay * MS)
        msg.init('carState').from_dict(dict(
            canValid=True, canTimeout=False, gearShifter='drive', vEgo=15.,
            leftBlindspot=True, rightBlindspot=True, leftBlindspotOem=True,
            blindspotSplitSourcesValid=True, leftBlindspotOnnx=True,
            pv5OemBlindspotValid=raw, pv5OemBlindspotMonoTime=START, pv5OemBlindspotRight=raw,
        ))
        input_events.append(msg)
    payload = b''.join(event.to_bytes() for event in input_events)
    monkeypatch.setattr('cluster_route_replay.read_log_bytes', lambda _: payload)
    frames = RouteLogParser().parse_file(Path('fixture.rlog'), log)
    first, late, invalid = map(frame_to_state, frames)
    assert not first.bsd_left and first.bsd_right
    assert followed(first.hud_track_vehicles) == ((32, 'L1'),)
    assert late.left_blindspot and not late.bsd_right and not late.hud_track_vehicles
    assert invalid.left_blindspot and not invalid.bsd_right
    middle = frame_to_state(blend_frames(frames[0], frames[1], .5))
    assert not middle.bsd_right and not middle.hud_track_vehicles


def test_live_uses_original_publisher_event_stamps():
    source = object.__new__(OpenpilotLiveSource)
    source.sm = SimpleNamespace(generations={'radarState': START}, logMonoTime={'radarState': START + 77 * MS})
    assert source._service_source_stamp('radarState') == START
    assert source._service_source_stamp('carState') == 0


def test_scene_keeps_same_id_once_and_does_not_color_neighbor():
    roles = (
        DetectedVehicle('L1', 12., 0., 'radarState', radar_track_id=32, followed=True, traffic_caution='critical'),
        DetectedVehicle('T35', 12.1, .2, 'radarState', radar_track_id=35, cut_in_stage='risk'),
    )
    state = replace(standby_state(), hud_track_vehicles=roles, onroad=True,
                    detected_vehicles=(replace(roles[0], followed=False, traffic_caution=''),),
                    radar_points=(RadarPoint('T32', 12., .01, 'liveTracks', radar_track_id=32),
                                  RadarPoint('T35', 12.1, .2, 'liveTracks', radar_track_id=35)))
    scene = build_cluster_scene(state, show_track_roles=True)
    boxes = {box.radar_track_id: box for box in scene.vehicles if box.radar_track_id is not None}
    assert set(boxes) == {32, 35}
    assert boxes[32].followed and boxes[32].traffic_caution == 'critical' and not boxes[32].cut_in_stage
    assert not boxes[35].followed and boxes[35].cut_in_stage == 'risk'
    assert not any(point.radar_track_id in boxes for point in scene.radar_points)
