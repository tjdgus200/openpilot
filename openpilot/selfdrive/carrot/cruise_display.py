"""Shared live Carrot cruise status for the onroad HUD and USB cluster."""
from openpilot.selfdrive.car.parallax_auto import CROSSING, READY, REQUESTS, SECTION

WAITING = (180, 180, 180, 230)
ACTIVE = (0, 255, 0, 230)


def _live_message(sm, service):
  valid = getattr(sm, "valid", None)
  alive = getattr(sm, "alive", None)
  if valid and alive and valid.get(service) and alive.get(service):
    try:
      return sm[service]
    except KeyError:
      return None
  return None


def carrot_cruise_label(sm) -> str:
  # Show + only while controlsd confirms that it is using the lateral channel.
  if getattr(_live_message(sm, "carState"), "parallaxAutoState", 0) not in (SECTION, CROSSING):
    return "Carrot"
  control = _live_message(sm, "carControl")
  if (getattr(getattr(control, "actuators", None), "parallaxActive", False)
      and getattr(control, "latActive", False)
      and getattr(_live_message(sm, "controlsState"), "parallaxSteeringActive", False)):
    return "Carrot+"
  return "Carrot"


def carrot_cruise_color(sm) -> tuple[int, int, int, int] | None:
  cs = _live_message(sm, "carState")
  if cs is None or getattr(cs, "brakeHoldActive", False) or getattr(cs, "softHoldActive", False):
    return None

  section = getattr(cs, "parallaxAutoState", 0)
  if section == READY:
    return WAITING
  if section in REQUESTS:
    # An automatic section can request assistance before the controller applies it.
    control = _live_message(sm, "carControl")
    applied = getattr(getattr(control, "actuators", None), "parallaxActive", False)
    return ACTIVE if applied else WAITING
  return ACTIVE if section == 0 and getattr(cs, "carrotCruise", 0) else None
