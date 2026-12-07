"""Attribute external HUD roles using the original publishing clock."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from itertools import islice
import math

from openpilot.common.hud_driving_feedback import LEAD_BRAKE_MIN_DECEL

from cluster_models import DetectedVehicle
from openpilot.selfdrive.controls.lib.cutin_helpers import is_corner_track_id, is_stable_corner_track_id

RADAR_AGE_NS = 200_000_000
PLAN_AGE_NS = 200_000_000
CONTROL_AGE_NS = 150_000_000
CAR_AGE_NS = 250_000_000
MODEL_AGE_NS = 250_000_000
CUT_IN_AGE_NS = 150_000_000
BRAKE_CONFIRM_NS = 300_000_000
TRAFFIC_CONFIRM_NS = 100_000_000
OEM_BSD_AGE_NS = 150_000_000


def current(stamp, now, age):
    return 0 < stamp <= now and now - stamp <= age


def read(obj, name, default=None):
    try:
        return getattr(obj, name)
    except AttributeError:
        return default


def finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def radar_valid(errors):
    return not any(read(errors, flag, False) for flag in
                   ('canError', 'radarFault', 'wrongConfig', 'radarUnavailableTemporary'))


def real_car(car):
    return bool(read(car, 'canValid', False) and not read(car, 'canTimeout', True))


def oem_bsd_observation(car, can_now):
    # The aggregate CarState flags can include corner data and ONNX detections.
    stamp = read(car, 'pv5OemBlindspotMonoTime', 0)
    if (not read(car, 'pv5OemBlindspotValid', False) or type(stamp) is not int
            or not 0 < stamp <= can_now or not can_now - stamp < OEM_BSD_AGE_NS):
        return False, False, 0
    return (bool(read(car, 'pv5OemBlindspotLeft', False)), bool(read(car, 'pv5OemBlindspotRight', False)),
            stamp + OEM_BSD_AGE_NS - can_now)


@dataclass(frozen=True, slots=True)
class Target:
    track_id: int | None
    distance: float
    lateral: float
    relative_speed: float
    speed: float | None
    lateral_speed: float | None
    acceleration: float | None

    @classmethod
    def read(cls, lead):
        if not read(lead, 'status'):
            return None
        raw_id = read(lead, 'radarTrackId')
        track_id = raw_id if read(lead, 'radar') and type(raw_id) is int and raw_id >= 0 else None
        d, y, v = (read(lead, field) for field in ('dRel', 'yRel', 'vRel'))
        if (not all(map(finite, (d, y, v)))
                or not (0. < d <= 180. and abs(y) <= 12.)):
            return None
        speed, lateral_speed, accel = (read(lead, field) for field in ('vLead', 'vLat', 'aLeadK'))
        return cls(track_id, d, -y, v, speed if finite(speed) else None,
                   -lateral_speed if finite(lateral_speed) else None, accel if finite(accel) else None)

    def detection(self, label, *, followed=False, cut_in_stage='', traffic_caution=''):
        return DetectedVehicle(
            label, self.distance, self.lateral, source='radarState', relative_speed_mps=self.relative_speed,
            absolute_speed_kph=self.speed * 3.6 if self.speed is not None else None,
            lateral_speed_mps=self.lateral_speed, acceleration_mps2=self.acceleration,
            ttc_s=self.distance / -self.relative_speed if self.relative_speed < -.15 else None,
            radar_track_id=self.track_id, followed=followed, primary=label in ("L1", "L2"),
            front_track_id=self.track_id if self.track_id is not None
            and not (is_corner_track_id(self.track_id) or is_stable_corner_track_id(self.track_id)) else None,
            cut_in_stage=cut_in_stage, traffic_caution=traffic_caution,
        )


@dataclass(frozen=True, slots=True)
class RadarPacket:
    stamp: int
    model_stamp: int
    leads: tuple[Target | None, Target | None]
    cut_ins: tuple[tuple[Target, str], ...]


@dataclass(frozen=True, slots=True)
class PlanPacket:
    stamp: int
    radar_stamp: int
    model_stamp: int
    slot: int | None
    acceleration: float | None
    fast_mask: int
    fast_track_id: int
    fast_tracks_stamp: int


def traffic_caution(target, confirmed):
    accel = target.acceleration
    closing = -target.relative_speed
    if accel is None or accel > -LEAD_BRAKE_MIN_DECEL or closing < 1.0:
        return ''
    ttc = target.distance / closing
    if confirmed and accel <= -2.0 and closing >= 2.0 and ttc <= 2.5:
        return 'critical'
    return 'caution' if ttc <= 6.0 else ''


class HudTrackRoles:
    def __init__(self):
        self.history = deque(maxlen=8)
        self.plans = deque(maxlen=8)
        self.references = ()
        self.controls = deque(maxlen=8)
        self.measurements = deque(maxlen=4)
        self.brake_id = None
        self.brake_since = 0
        self.last_evaluation = 0
        self.traffic_samples = {}

    def radar(self, data, stamp):
        if not stamp or not radar_valid(read(data, 'radarErrors')):
            self.history.clear()
            return
        if self.history and stamp <= self.history[-1].stamp:
            if stamp == self.history[-1].stamp:
                return
            self.history.clear()
        model_stamp = read(data, 'mdMonoTime', 0)
        leads = tuple(Target.read(read(data, name)) for name in ('leadOne', 'leadTwo'))
        cut_ins = []
        for raw, stage in ((read(data, 'leadCutInRisk'), 'risk'),
                           *((item, 'confirmed') for item in islice(read(data, 'leadsCutIn', ()), 32))):
            target = Target.read(raw)
            if target is not None and target.track_id is not None:
                cut_ins.append((target, stage))
        self.history.append(RadarPacket(stamp, model_stamp, leads, tuple(cut_ins)))

    def longitudinal_plan(self, data, stamp):
        accel = read(data, 'aTarget')
        if not stamp:
            self.plans.clear()
            return
        if self.plans and stamp <= self.plans[-1].stamp:
            if stamp == self.plans[-1].stamp:
                return
            self.plans.clear()
        self.plans.append(PlanPacket(
            stamp, read(read(data, 'deprecated'), 'radarStateMonoTime', 0), read(data, 'modelMonoTime', 0),
            {'lead0': 0, 'lead1': 1}.get(str(read(data, 'longitudinalPlanSource', ''))),
            accel if finite(accel) else None, read(data, 'fastLeadMask', 0), read(data, 'fastLeadTrackId', -1),
            read(data, 'liveTracksMonoTime', 0),
        ))

    def car_control(self, data, stamp):
        if not stamp:
            self.controls.clear()
            return
        if self.controls and stamp < self.controls[-1][0]:
            self.controls.clear()
        self.controls.append((stamp, bool(read(data, 'longActive', False))))

    def live_tracks(self, data, stamp):
        if not stamp or not radar_valid(read(data, 'errors')):
            self.measurements.clear()
            return
        if self.measurements and stamp < self.measurements[-1][0]:
            self.measurements.clear()
        measured = set()
        duplicate_ids = set()
        for raw in islice(read(data, 'points', ()), 128):
            track_id = read(raw, 'trackId', -1)
            if track_id < 0 or not read(raw, 'measured', False):
                continue
            if track_id in measured:
                duplicate_ids.add(track_id)
            if all(finite(read(raw, field)) for field in ('dRel', 'yRel', 'vRel')):
                measured.add(track_id)
        self.measurements.append((stamp, measured - duplicate_ids))

    def observe(self, service, data, stamp):
        update = {
            'radarState': self.radar, 'longitudinalPlan': self.longitudinal_plan,
            'carControl': self.car_control, 'liveTracks': self.live_tracks,
        }.get(service)
        if update is not None:
            update(data, stamp)

    def applied_plan(self, control_stamp):
        if control_stamp:
            # Longitudinal plans and controls publish independently. Retain the
            # newest plan the active controls packet could actually have consumed.
            return next((plan for plan in reversed(self.plans) if plan.stamp <= control_stamp), None)
        return None

    def followed_target(self, records, plan, control_stamp, now):
        radar = records[-1]
        if (plan.slot is None
                or not current(control_stamp, now, CONTROL_AGE_NS)
                or not current(plan.stamp, now, PLAN_AGE_NS)
                or not current(plan.radar_stamp, now, RADAR_AGE_NS)
                or not current(plan.model_stamp, now, MODEL_AGE_NS)
                or not current(radar.model_stamp, now, MODEL_AGE_NS)
                or not radar.model_stamp <= radar.stamp
                or not plan.radar_stamp <= plan.stamp <= control_stamp):
            return None
        identity = {
            stamp: (md, (first, second))
            for stamp, md, first, second in self.references
            if current(stamp, now, RADAR_AGE_NS) and stamp <= radar.stamp
        }
        identity.update((
            record.stamp, (record.model_stamp, tuple(lead.track_id if lead else None for lead in record.leads))
        ) for record in records)
        reference = identity.get(plan.radar_stamp)
        if reference is not None:
            model_stamp, track_ids = reference
            if not current(model_stamp, now, MODEL_AGE_NS) or model_stamp > min(plan.radar_stamp, plan.model_stamp):
                return None
            track_id = track_ids[plan.slot]
        elif plan.slot == 0 and plan.fast_mask & 1 and plan.fast_track_id >= 0:
            # The planner records the exact identity of an overlaid leadOne.
            track_id = plan.fast_track_id
        else:
            return None
        if plan.fast_mask & (1 << plan.slot):
            if not (track_id is not None and plan.radar_stamp <= plan.fast_tracks_stamp <= plan.stamp
                    and current(plan.fast_tracks_stamp, now, RADAR_AGE_NS)
                    and (plan.slot == 1 or plan.fast_track_id == track_id)):
                return None
        if track_id is None:
            # Vision lead slots have no persistent identity across radar packets.
            return radar.leads[plan.slot] if plan.radar_stamp == radar.stamp else None
        if any(track_id not in ids for stamp, (_, ids) in identity.items() if stamp > plan.radar_stamp):
            return None
        preferred = radar.leads[plan.slot]
        if preferred is not None and preferred.track_id == track_id:
            return preferred
        return next((lead for lead in radar.leads if lead is not None and lead.track_id == track_id), None)

    def evaluate(self, now, car, car_stamp, *, radar_alive=True, plan_alive=True, control_alive=True, tracks_alive=True):
        if not radar_alive:
            self.history.clear()
        records = tuple(record for record in self.history if record.stamp <= now)
        radar = records[-1] if records else None
        if (not radar_alive or radar is None or not current(radar.stamp, now, RADAR_AGE_NS)
                or not (0 < radar.model_stamp <= radar.stamp)
                or not current(radar.model_stamp, now, MODEL_AGE_NS)
                or not current(car_stamp, now, CAR_AGE_NS) or not real_car(car) or str(read(car, 'gearShifter')) != 'drive'):
            self.brake_since = self.brake_id = None
            self.last_evaluation = 0
            self.traffic_samples.clear()
            return (), None, 0

        control_stamp, long_active = next((record for record in reversed(self.controls) if record[0] <= now), (0, False))
        plan = self.applied_plan(control_stamp) if plan_alive and control_alive and long_active and not read(car, 'gasPressed', True) else None
        followed = self.followed_target(records, plan, control_stamp, now) if plan is not None else None
        confirmed_braking = self._braking(followed, plan, now)
        stages = {}
        expiry = min(radar.stamp + RADAR_AGE_NS, radar.model_stamp + MODEL_AGE_NS, car_stamp + CAR_AGE_NS)
        if followed is not None:
            expiry = min(expiry, control_stamp + CONTROL_AGE_NS, plan.stamp + PLAN_AGE_NS,
                         plan.radar_stamp + RADAR_AGE_NS, plan.model_stamp + MODEL_AGE_NS)
        tracks_stamp, measured = next((record for record in reversed(self.measurements) if record[0] <= now), (0, ()))
        if tracks_alive and current(radar.model_stamp, now, CUT_IN_AGE_NS) and current(tracks_stamp, now, CUT_IN_AGE_NS):
            for target, stage in radar.cut_ins:
                if target.track_id in measured and (stage == 'confirmed' or target.track_id not in stages):
                    stages[target.track_id] = target, stage
        if stages:
            expiry = min(expiry, radar.model_stamp + CUT_IN_AGE_NS, tracks_stamp + CUT_IN_AGE_NS)

        traffic_samples = {}
        vehicles = {}
        for label, lead in zip(('L1', 'L2'), radar.leads, strict=True):
            if lead is None:
                continue
            key = lead.track_id if lead.track_id is not None else label
            if key in vehicles:
                continue
            _, stage = stages.pop(lead.track_id, (lead, ''))
            is_followed = lead is followed or (
                followed is not None and lead.track_id is not None and followed.track_id == lead.track_id
            )
            caution = self._traffic_caution(lead, radar.stamp, is_followed or stage == 'confirmed', traffic_samples)
            if is_followed:
                label = 'L2' if radar.leads[1] is followed and radar.leads[0] is not followed else 'L1'
            vehicles[key] = lead.detection(
                label, followed=is_followed, cut_in_stage=stage,
                traffic_caution=caution,
            )
        for track_id, (target, stage) in stages.items():
            vehicles[track_id] = target.detection(
                f'T{track_id}', cut_in_stage=stage,
                traffic_caution=self._traffic_caution(target, radar.stamp, stage == 'confirmed', traffic_samples),
            )
        self.traffic_samples = traffic_samples
        return tuple(vehicles.values()), followed if confirmed_braking else None, expiry

    def _traffic_caution(self, target, stamp, confirmed, samples):
        if target.track_id is None:
            return ''
        severity = traffic_caution(target, confirmed)
        if not severity:
            return ''
        prior_stamp, started, critical_since = self.traffic_samples.get(target.track_id, (stamp, stamp, None))
        if stamp < prior_stamp or stamp - prior_stamp > CONTROL_AGE_NS:
            started, critical_since = stamp, None
        if severity == 'critical':
            critical_since = stamp if critical_since is None else critical_since
        else:
            critical_since = None
        samples[target.track_id] = stamp, started, critical_since
        # A retransmission of a single radar packet cannot establish persistence.
        if stamp - started < TRAFFIC_CONFIRM_NS:
            return ''
        # A single new critical sample stays at caution until repeated.
        return 'caution' if severity == 'critical' and critical_since == stamp else severity

    def _braking(self, target, plan, now):
        if (target is None or target.track_id is None or plan.acceleration is None or target.acceleration is None
                or plan.acceleration > -LEAD_BRAKE_MIN_DECEL or target.acceleration > -LEAD_BRAKE_MIN_DECEL):
            self.brake_since = self.brake_id = None
            self.last_evaluation = 0
            return False
        if (self.brake_id != target.track_id or not current(self.last_evaluation, now, CONTROL_AGE_NS)):
            self.brake_id, self.brake_since = target.track_id, now
        self.last_evaluation = now
        return now - self.brake_since >= BRAKE_CONFIRM_NS
