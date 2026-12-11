"""Transfer a selected PV5 collision sound edge to the existing vehicle HUD."""

REQUEST_MAX_AGE_NS = 150_000_000
CLUSTER_SEND_INTERVAL_NS = 50_000_000

COLLISION_ALERTS = {
  'pv5CollisionRisk/permanent': ('prompt', 1),
  'pv5SccDecel/warning': ('prompt', 1),
  'fcw/permanent': ('stopStop', 2),
  'aeb/permanent': ('stopStop', 3),
  'stockAeb/permanent': ('stopStop', 3),
}
QUIET_COLLISION_ALERTS = {
  'pv5CollisionRiskSilent/permanent': 'pv5CollisionRisk/permanent',
  'pv5SccDecelSilent/warning': 'pv5SccDecel/warning',
}
INFORMATIONAL_ALERTS = {
  'systemReady/permanent': 'systemReady',
  'pv5SccDecelInfo/warning': 'none',
}


class CollisionChimeRequest:
  def __init__(self):
    self.last_stamp = 0
    self.peak = 0
    self.seen_prompts = set()
    self.clear_since = None
    self.request_stamp = 0
    self.request_until = 0

  def update(self, state, stamp, now, *, valid, dm_active):
    if not valid or not 0 < stamp <= now or now - stamp > REQUEST_MAX_AGE_NS or stamp < self.last_stamp:
      # Missing evidence cancels the request but cannot re-arm a sustained alert.
      self.request_stamp = 0
      self.clear_since = None
      return 0

    if dm_active or now > self.request_until:
      self.request_stamp = 0
    if stamp == self.last_stamp:
      return self.request_stamp
    if stamp > self.last_stamp + REQUEST_MAX_AGE_NS:
      self.clear_since = None
    self.last_stamp = stamp

    alert_type, sound, status = state.alertType, str(state.alertSound), str(state.alertStatus)
    expected_sound, level = COLLISION_ALERTS.get(alert_type, (None, 0))
    if level and sound == expected_sound and status == 'critical':
      self.clear_since = None
      if level == 1:
        new_edge = alert_type not in self.seen_prompts
        self.seen_prompts.add(alert_type)
      else:
        new_edge = level > self.peak
        self.peak = max(level, self.peak)
      if new_edge and not dm_active:
        self.request_stamp = stamp
        self.request_until = stamp + REQUEST_MAX_AGE_NS
    elif alert_type in QUIET_COLLISION_ALERTS and sound == 'none' and status == 'critical':
      # These producers already own the episode and severity rearm. Their next
      # audible selection after the silent counterpart is a new sound edge.
      self.clear_since = None
      self.seen_prompts.discard(QUIET_COLLISION_ALERTS[alert_type])
    else:
      if self.clear_since is None:
        self.clear_since = stamp
      elif stamp - self.clear_since >= REQUEST_MAX_AGE_NS:
        self.peak = 0
        self.seen_prompts.clear()
      if status == 'normal' and INFORMATIONAL_ALERTS.get(alert_type) == sound:
        # Give the already selected collision cue its first 20 Hz send slot.
        self.request_until = min(self.request_until, self.request_stamp + CLUSTER_SEND_INTERVAL_NS)
        if now > self.request_until:
          self.request_stamp = 0
      elif alert_type or sound != 'none' or status != 'normal':
        self.request_stamp = 0

    return self.request_stamp
