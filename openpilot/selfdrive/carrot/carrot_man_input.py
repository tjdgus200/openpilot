import time


CARROT_MAN_TIMEOUT = 1.0


def get_fresh_carrot_man(sm, now_s: float):
  """Return a real, recently received CarrotMan message.

  carrotMan is registered as an on-demand service, so alive/valid alone do not
  prove that the publisher is active.
  """
  service = 'carrotMan'
  if not (getattr(sm, 'seen', {}).get(service) and sm.alive.get(service) and sm.valid.get(service)):
    return None
  age = now_s - sm.recv_time[service]
  if not 0.0 <= age <= CARROT_MAN_TIMEOUT:
    return None
  return sm[service]


def get_carrot_man(sm):
  """Return a positive navigation cap. The planner handles traffic/lead stopping."""
  carrot_man = get_fresh_carrot_man(sm, time.monotonic())
  return carrot_man if carrot_man is not None and 0 < carrot_man.desiredSpeed <= 250 else None
