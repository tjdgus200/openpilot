"""PV5 model y is positive to the right. Only body-relative consumers translate it."""

RIGHT_M = .10


def corrected_geometry(model):
  return bool(getattr(getattr(model, 'meta', None), 'pv5LaneHeightApplied', False))


def body_offset(model, legacy=0.):
  return RIGHT_M if corrected_geometry(model) else legacy
