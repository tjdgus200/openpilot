"""PC-only streaming triage. Thresholds identify review candidates, not defects."""

import argparse
from collections import Counter, deque
import json
import math
from pathlib import Path
import re
import time

from openpilot.system.pv5_incidents.archive_sanitize import excluded
from openpilot.system.pv5_incidents.archive_stream import decoded, messages
from tools.pv5_archive.schema import full_schema
from openpilot.system.pv5_incidents.priority import REPORTABLE_ALERTS, CRITICAL_ALERTS, FAULT_ALERTS


def number(value):
  return float(value) if type(value) in (int, float) and math.isfinite(value) else None


def recent(sample, stamp, ttl):
  return sample if sample and sample[1] is not None and 0 <= stamp - sample[0] <= ttl else None


def preceding(history, stamp):
  for sample in reversed(history):
    if sample[0] <= stamp:
      return recent(sample, stamp, 0.15)
  return None


def observe(history, sample):
  if not history or sample[0] >= history[-1][0]:
    history.append(sample)


class Triage:
  def __init__(self):
    self.counts, self.candidates = Counter(), {}
    self.first, self.last = None, None
    self.previous, self.last_sample = None, -1.0
    self.lead, self.scc = None, None
    self.samples, self.errors = [], set()
    self.source_commit, self.vehicle = None, None
    self.regressions, self.invalid, self.privacy_removed = 0, 0, 0
    self.event_markers, self.marker_last, self.previous_radar = [], {}, None
    self.controls, self.pose_accel, self.motion = (deque(maxlen=32) for _ in range(3))
    self.radar_since = None
    self.wheel_peak = deque(maxlen=128)
    self.fault_context = {}

  def record_fault_context(self, name, stamp):
    motion = preceding(self.motion, stamp)
    controls = preceding(self.controls, stamp)
    if motion is None:
      state = 'motion_unknown'
    elif abs(motion[1]) < 2:
      state = 'below_2_mps'
    elif controls is None:
      state = 'moving_control_unknown'
    else:
      state = 'moving_control_active' if controls[1] or controls[2] else 'moving_control_inactive'
    entry = self.fault_context.setdefault(name, {}).setdefault(state, {
      'count': 0, 't': round(stamp - self.first, 6),
      'v': round(motion[1], 3) if motion else None,
      'lat_active': controls[1] if controls else None,
      'long_active': controls[2] if controls else None,
    })
    entry['count'] += 1

  def record_wheel_spread(self, cs, stamp, speed):
    while self.wheel_peak and stamp - self.wheel_peak[0][0] > 0.3:
      self.wheel_peak.popleft()
    if abs(speed) < 2 or str(cs.gearShifter) != 'drive' or not cs._has('wheelSpeeds'):
      return
    wheel = cs.wheelSpeeds
    values = (wheel.fl, wheel.fr, wheel.rl, wheel.rr)
    if all(math.isfinite(value) and value >= 0 for value in values):
      spread = (max(values) - min(values)) * 3.6
      while self.wheel_peak and self.wheel_peak[-1][1] <= spread:
        self.wheel_peak.pop()
      self.wheel_peak.append((stamp, spread))

  def candidate(self, name, stamp):
    if name not in self.candidates and len(self.candidates) < 16:
      self.candidates[name] = {'kind': name, 'first_seconds': round(stamp - self.first, 3), 'count': 0}
    if name in self.candidates:
      self.candidates[name]['count'] = min(100000, self.candidates[name]['count'] + 1)
    relative = stamp - self.first
    important = name in ('recorded_stock_aeb', 'recorded_system_disable', 'radar_value_jump', 'new_close_target')
    if important and len(self.event_markers) < 128 and relative - self.marker_last.get(name, -100) >= 0.5:
      self.event_markers.append({'kind': name, 't': round(relative, 3)})
      self.marker_last[name] = relative

  def accept(self, event):
    topic = event.which()
    self.counts[topic] += 1
    if excluded(topic):
      self.privacy_removed += 1
      raise ValueError('received_excluded_media')
    stamp = event.logMonoTime / 1e9
    if topic == 'initData':
      commit = str(event.initData.gitCommit)
      if re.fullmatch(r'[0-9a-f]{40}', commit):
        self.source_commit = commit
      return  # Boot init timestamp is NOT the segment start.
    if topic == 'carParams':
      self.vehicle = str(event.carParams.carFingerprint)
    extra = topic in ('carControl', 'livePose')
    if not extra and topic not in ('carState', 'radarState', 'carOutput', 'selfdriveState', 'onroadEvents', 'modelV2'):
      return
    if not math.isfinite(stamp) or stamp <= 0:
      self.invalid += 1
      return
    if not extra:
      if self.first is None:
        self.first = stamp
      self.last = max(self.last or stamp, stamp)
    if not event.valid:
      self.invalid += 1
      if topic == 'carState':
        observe(self.motion, (stamp, None))
      elif topic == 'carControl':
        observe(self.controls, (stamp, None))
      elif topic == 'livePose':
        observe(self.pose_accel, (stamp, None))
      elif topic == 'radarState':
        self.radar_since = self.previous_radar = self.lead = None
      return
    if topic == 'carControl':
      control = event.carControl
      observe(self.controls, (stamp, bool(control.latActive), bool(control.longActive),
                              number(control.actuators.accel) if control._has('actuators') else None))
    elif topic == 'livePose':
      pose = event.livePose
      accel = number(pose.accelerationDevice.x) if pose.sensorsOK and pose.accelerationDevice.valid else None
      observe(self.pose_accel, (stamp, accel))
    elif topic == 'radarState':
      lead = event.radarState.leadOne
      self.lead = (stamp, bool(lead.status), number(lead.dRel), number(lead.vRel))
      distance, relative = number(lead.dRel), number(lead.vRel)
      radar = (stamp, bool(lead.status), distance, relative, bool(lead.radar), int(lead.radarTrackId))
      previous = self.previous_radar
      identified = radar[1] and radar[4] and radar[5] >= 0 and distance is not None and distance > 0 and relative is not None
      continues = (self.radar_since is not None and recent(previous, stamp, 0.25)
                   and stamp > previous[0] and radar[5] == previous[5])
      self.radar_since = (self.radar_since if continues else stamp) if identified else None
      if previous and radar[1] and previous[1] and distance is not None and relative is not None and 0 < distance < 250:
        dt = stamp - previous[0]
        if 0.01 <= dt <= 0.25 and previous[2] is not None and previous[3] is not None:
          same = radar[4] and previous[4] and radar[5] >= 0 and radar[5] == previous[5]
          moving = self.previous and 0 <= stamp - self.previous[0] <= 0.3 and self.previous[1] >= 2
          if same and (moving or relative < -1) and (
            abs(distance - (previous[2] + previous[3] * dt)) >= max(3, previous[2] * 0.25) or abs(relative - previous[3]) >= 8
          ):
            self.candidate('radar_value_jump', stamp)
          elif not same and previous[2] - distance >= 8 and distance <= 25 and relative < -1:
            self.candidate('new_close_target', stamp)
      self.previous_radar = radar
    elif topic == 'carOutput':
      actuator = event.carOutput.actuatorsOutput
      fresh = actuator.pv5SccWarningVersion == 1 and 0 <= stamp - actuator.pv5SccWarningMonoTime / 1e9 < 0.3
      self.scc = (stamp, bool(actuator.pv5SccDecelActive), number(actuator.pv5SccWarningRaw),
                  number(actuator.pv5SccWarningBaseAccel), number(actuator.accel), fresh)
    elif topic == 'onroadEvents':
      for value in event.onroadEvents:
        name = str(value.name)
        if name in REPORTABLE_ALERTS:
          if len(self.errors) < 32:
            self.errors.add(name)
          self.candidate('recorded_critical_alert' if name in CRITICAL_ALERTS else 'recorded_system_fault', stamp)
        if name in FAULT_ALERTS:
          self.record_fault_context(name, stamp)
        if value.immediateDisable or value.softDisable:
          self.candidate('recorded_system_disable', stamp)
          name = str(value.name)
          if re.fullmatch(r'[A-Za-z0-9_]{1,80}', name) and len(self.errors) < 32:
            self.errors.add(name)
    elif topic == 'carState':
      cs = event.carState
      speed, accel = number(cs.vEgo), number(cs.aEgo)
      valid_speed = speed is not None and cs.canValid and not cs.canTimeout
      observe(self.motion, (stamp, speed if valid_speed else None))
      if not valid_speed or accel is None:
        self.invalid += 1
        return
      previous = self.previous
      if previous and stamp <= previous[0]:
        self.regressions += 1
        return
      jerk = None
      if previous and 0.005 <= stamp - previous[0] <= 0.25:
        jerk = (accel - previous[2]) / (stamp - previous[0])
        if previous[3] and not cs.cruiseState.enabled:
          self.candidate('cruise_release', stamp)
        if jerk <= -5 and speed >= 2:
          self.candidate('negative_jerk', stamp)
      if accel <= -3 and speed >= 2:
        self.candidate('hard_deceleration', stamp)
      if cs.stockAeb:
        self.candidate('recorded_stock_aeb', stamp)
      self.record_wheel_spread(cs, stamp, speed)
      if stamp - self.last_sample >= 0.099:
        if len(self.samples) >= 2400:
          raise ValueError('analysis_duration_budget')
        row = {'t': round(stamp - self.first, 3), 'v': round(speed, 3), 'a': round(accel, 3), 'jerk': round(jerk, 3) if jerk is not None else None}
        row['brake_pressed'], row['gas_pressed'] = bool(cs.brakePressed), bool(cs.gasPressed)
        if controls := preceding(self.controls, stamp):
          row['lat_active'], row['long_active'], row['requested_accel'] = controls[1:]
        if pose := preceding(self.pose_accel, stamp):
          row['device_accel_x'] = round(pose[1], 3)
        if self.wheel_peak:
          peak_stamp, spread = self.wheel_peak[0]
          row['wheel_spread_kph'] = round(spread, 2)
          row['wheel_spread_age_s'] = round(stamp - peak_stamp, 3)
        if self.lead and 0 <= stamp - self.lead[0] <= 0.3 and self.lead[1]:
          distance, relative = self.lead[2:]
          if distance is not None and relative is not None and distance > 0:
            row['lead_distance'], row['lead_relative_speed'] = distance, relative
            row['lead_radar'] = self.previous_radar[4]
            if self.radar_since is not None:
              row['lead_radar_same_id_s'] = round(self.lead[0] - self.radar_since, 3)
              row['lead_age_s'] = round(stamp - self.lead[0], 3)
            if relative < -0.5 and distance / -relative < 2.0:
              self.candidate('short_recorded_ttc', stamp)
        if self.scc and 0 <= stamp - self.scc[0] <= 0.3:
          row['scc_active'], row['scc_raw'], row['base_accel'], row['command_accel'], row['scc_metadata_fresh'] = self.scc[1:]
          if self.scc[1]:
            self.candidate('scc_deceleration_assist', stamp)
        self.samples.append(row)
        self.last_sample = stamp
      self.previous = (stamp, speed, accel, bool(cs.cruiseState.enabled))

  def result(self):
    missing = [name for name in ('carParams', 'carState', 'radarState', 'carOutput', 'modelV2', 'onroadEvents') if not self.counts[name]]
    return {
      'version': 1,
      'status': 'review_candidates' if self.candidates else 'no_threshold_candidate',
      'source_commit': self.source_commit,
      'vehicle_pv5': self.vehicle == 'KIA_PV5',
      'duration_seconds': round(self.last - self.first, 3) if self.first is not None else None,
      'topic_counts': dict(self.counts),
      'candidates': list(self.candidates.values()),
      'error_codes': sorted(self.errors),
      'missing_services': missing,
      'invalid_messages': self.invalid,
      'time_regressions': self.regressions,
      'min_accel': min((row['a'] for row in self.samples), default=None),
      'max_speed': max((row['v'] for row in self.samples), default=None),
      'samples': self.samples,
      'event_markers': self.event_markers,
      'fault_context': self.fault_context,
      'visual_semantics_evaluated': False,
      'conclusion': 'Threshold candidates require context; driver cancellation and legitimate hazard responses are not software defects.',
      'next_check': 'Review synchronized road recording, recorded CAN/control/lead timelines and the recorded source version. No tuning or deployment.',
    }


def analyze(path, schema, check=lambda: True, *, event_anchor=None):
  triage = Triage()
  diagnostics = None
  if event_anchor is not None:
    from tools.pv5_archive.event_diagnostics import EventDiagnostics
    diagnostics = EventDiagnostics(event_anchor, schema)
  wall, cpu, count = time.monotonic(), time.process_time(), 0

  def budget():
    check()
    if time.monotonic() - wall > 180 or time.process_time() - cpu > 90:
      raise ValueError('analysis_time_budget')

  with decoded(Path(path)) as stream:
    for frame in messages(stream, budget):
      count += 1
      if count > 2000000:
        raise ValueError('analysis_message_budget')
      with schema.Event.from_bytes(frame, traversal_limit_in_words=2**21) as event:
        triage.accept(event)
        if diagnostics is not None:
          diagnostics.accept(event)
  result = triage.result()
  return diagnostics.result(result, triage.first) if diagnostics is not None else result


def main():
  parser = argparse.ArgumentParser()
  parser.add_argument('--input', type=Path, required=True)
  parser.add_argument('--output', type=Path, required=True)
  args = parser.parse_args()
  with full_schema() as schema:
    result = analyze(args.input, schema)
  args.output.write_text(json.dumps(result, ensure_ascii=False, allow_nan=False) + '\n', encoding='utf-8')


if __name__ == '__main__':
  main()
