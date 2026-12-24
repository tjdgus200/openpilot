"""Admission and publication proof for an explicit PV5 USB model change."""
import math
import time

from openpilot.common import pv5_live_switch as live
from openpilot.selfdrive.modeld.model_join import may_join


SERVICES = ('carState', 'selfdriveState', 'carControl')
CAMERA_AGE = .15


def disengaged(sm, now):
  try:
    if not all(sm.valid[name] and sm.alive[name]
               and 0 <= now - sm.recv_time[name] < .25
               and 0 <= now - sm.logMonoTime[name] * 1e-9 < .25
               for name in SERVICES):
      return False
    car, driving, control = (sm[name] for name in SERVICES)
    return (car.canValid and not car.canTimeout and not car.stockAeb and not car.cruiseState.enabled
            and math.isfinite(car.vEgo) and math.isfinite(car.vEgoRaw)
            and str(driving.state) == 'disabled' and not driving.enabled and not driving.active
            and not control.enabled and not control.latActive and not control.longActive)
  except (KeyError, AttributeError, ValueError, TypeError):
    return False


def ready_for(status, request, sha256):
  peer = status.get('peer')
  return (isinstance(peer, dict) and status.get('state') == 'ready' and status.get('transport') == 'usb'
          and status.get('sha256') == sha256 and peer.get('loaded') == sha256
          and peer.get('carrot_host') == 'jetson' and peer.get('carrot_source_commit') == request['source_commit'])


class LiveHandoff:
  def __init__(self):
    self.request = None
    self.next_poll = self.next_ack = 0.
    self.failed = self.last_ack_phase = None
    self.publication = self.active_ack = None
    self.sm = None
    self.camera_eof = 0.
    self.calibrated = False

  def update(self, metadata, now):
    self.camera_eof = metadata.timestamp_eof * 1e-9
    if now >= self.next_poll:
      self.refresh(now, .2)

  def refresh(self, now, delay):
    request = live.request()
    if request is not None:
      if self.request is None or self.request['token'] != request['token']:
        self.next_ack = 0.
        self.active_ack = self.last_ack_phase = None
      self.request = request
      if request['state'] == 'failed':
        self.sm = None
    self.next_poll = now + delay
    return request

  def can_switch(self, *, require_legacy=False):
    now = time.monotonic()
    if not self.calibrated or self.camera_eof <= 0 or not 0 <= now - self.camera_eof < CAMERA_AGE:
      return False
    if self.sm is None:
      from openpilot.cereal.messaging import SubMaster
      self.sm = SubMaster(list(SERVICES))
    self.sm.update(0)
    now = time.monotonic()
    if not 0 <= now - self.camera_eof < CAMERA_AGE or not disengaged(self.sm, now):
      return False
    if self.request and self.request.get('deferred') and not require_legacy:
      # An automatic retry may be much later than the driver's explicit pick.
      # Revalidate both before inference and immediately before publication.
      car = self.sm['carState']
      if (str(getattr(car, 'gearShifter', '')) != 'park' or not getattr(car, 'standstill', False)
          or car.vEgoRaw != 0. or abs(car.vEgo) >= .01):
        return False
    return not require_legacy or may_join(now, self.sm, self.sm.valid, self.sm.recv_time)

  def ack(self, request, phase):
    now = time.monotonic()
    revoking = phase == 'waiting_control' and self.last_ack_phase == 'internal'
    if not revoking and now < self.next_ack and (phase in ('internal', 'waiting_control')
                                                 or phase == 'active' and self.active_ack is not None):
      return False
    written = live.ack(request, phase)
    self.next_ack = now + .1
    if written:
      self.last_ack_phase = phase
    if phase == 'failed':
      self.failed = request['token']
    if phase in ('failed', 'active'):
      self.sm = None
    if phase == 'active':
      self.active_ack = None if written else request
    return written

  def after_inference(self, request, stages):
    latest = self.refresh(time.monotonic(), .1)
    return (latest is not None and latest['state'] in stages
            and all(latest[name] == request[name] for name in ('token', 'target', 'sha256', 'source_commit'))
            and self.can_switch(require_legacy=latest['state'] == 'active'))
