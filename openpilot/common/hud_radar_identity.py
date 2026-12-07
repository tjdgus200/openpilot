"""Bounded radar identity evidence for the display transport."""
from collections import deque
from itertools import islice
import math

MAX_RECORDS = 8
MAX_AGE_NS = 200_000_000
RADAR_ERRORS = ('canError', 'radarFault', 'wrongConfig', 'radarUnavailableTemporary')


def lead_identity(lead):
  if (lead.status and lead.radar and lead.radarTrackId >= 0
      and 0. < lead.dRel <= 180. and abs(lead.yRel) <= 12. and math.isfinite(lead.vRel)):
    return lead.radarTrackId
  return None


class RadarIdentityHistory:
  def __init__(self):
    self.records = deque(maxlen=MAX_RECORDS)

  def clear(self):
    self.records.clear()

  def observe(self, event):
    radar = event.radarState
    ns = event.logMonoTime
    md = radar.mdMonoTime
    if not 0 < ns:
      return
    if self.records and ns <= self.records[-1][0]:
      if ns == self.records[-1][0]:
        return
      self.clear()
    if not event.valid or not 0 < md <= ns or any(getattr(radar.radarErrors, key) for key in RADAR_ERRORS):
      self.records.append((ns, 0, None, None))
      return
    self.records.append((ns, md, lead_identity(radar.leadOne), lead_identity(radar.leadTwo)))

  def packet(self, now, radar_ns):
    return tuple(record for record in self.records if 0 <= now - record[0] <= MAX_AGE_NS and record[0] <= radar_ns)


def parsed_history(value):
  if not isinstance(value, (list, tuple)):
    return ()
  records = []
  for item in islice(value, MAX_RECORDS):
    if not isinstance(item, (list, tuple)) or len(item) != 4:
      return ()
    ns, md, *ids = item
    if not (type(ns) is int and type(md) is int and 0 < ns and 0 <= md <= ns
            and all(i is None or type(i) is int and 0 <= i < 2**31 for i in ids)
            and (md != 0 or ids == [None, None]) and (not records or records[-1][0] < ns)):
      return ()
    records.append((ns, md, *ids))
  return tuple(records)
