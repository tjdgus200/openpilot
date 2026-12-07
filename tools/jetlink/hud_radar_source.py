"""Read the normal HUD radar stream and retain a bounded identity summary."""
from openpilot.cereal.services import SERVICE_LIST
from openpilot.common.hud_radar_identity import MAX_RECORDS, RadarIdentityHistory

SERVICE = 'radarState'
ALIVE_SECONDS = 10. / SERVICE_LIST[SERVICE].frequency


def radar_socket_errors(messaging):
  return OSError, getattr(messaging, 'IpcError', OSError)


class HudRadarSource:
  def __init__(self, messaging):
    self.socket_errors = radar_socket_errors(messaging)
    self.socket = messaging.sub_sock(SERVICE, conflate=False)
    self.decode = messaging.log_from_bytes
    self.initial = messaging.new_message(SERVICE).as_reader().radarState
    self.history = RadarIdentityHistory()

  def close(self):
    self.history.clear()
    self.socket = None

  def update(self, sm, now, *, record):
    if not record:
      self.history.clear()
    newest = None
    raw = None
    sm.data.setdefault(SERVICE, self.initial)
    sm.recv_time.setdefault(SERVICE, 0.)
    sm.logMonoTime.setdefault(SERVICE, 0)
    sm.valid.setdefault(SERVICE, False)
    for _ in range(MAX_RECORDS):
      try:
        message = self.socket.receive(non_blocking=True)
      except self.socket_errors:
        self.history.clear()
        sm.valid[SERVICE] = False
        raw = None
        newest = None
        break
      if message is None:
        break
      if record:
        try:
          event = self.decode(message)
          if event.which() != SERVICE:
            continue
          self.history.observe(event)
        except Exception:
          self.history.clear()
          sm.valid[SERVICE] = False
          raw = None
          newest = None
          continue
        newest = event
      else:
        raw = message
    if raw is not None:
      try:
        event = self.decode(raw)
        if event.which() == SERVICE:
          newest = event
      except Exception:
        sm.valid[SERVICE] = False
    if newest is not None:
      published = newest.logMonoTime / 1e9
      # A bounded read can stop partway through a backlog. Use the original
      # publication age for liveness and do not re-stamp an old radar packet.
      if 0. < published <= now + .005 and now - published < ALIVE_SECONDS:
        sm.data[SERVICE] = newest.radarState
        sm.logMonoTime[SERVICE] = newest.logMonoTime
        sm.recv_time[SERVICE] = min(published, now)
        sm.valid[SERVICE] = newest.valid
      else:
        newest = None
        sm.valid[SERVICE] = False
    sm.updated[SERVICE] = newest is not None
    sm.alive[SERVICE] = 0 < sm.recv_time[SERVICE] and now - sm.recv_time[SERVICE] < ALIVE_SECONDS
