PARAM = "Pv5SteerRecoveryMode"
LEGACY_SIMPLE = "Pv5SimpleSteerRecovery"
LEGACY_SOFT = "Pv5SoftSteerReentry"
STOCK, SIMPLE, ADAPTIVE = range(3)


def parse_recovery_mode(value) -> int | None:
  if type(value) is int:
    return value if value in (STOCK, SIMPLE, ADAPTIVE) else None
  if isinstance(value, (bytes, str)) and value in (b"0", b"1", b"2", "0", "1", "2"):
    return int(value)
  return None


def legacy_recovery_mode(*, simple: bool, soft: bool) -> int:
  if soft:
    return ADAPTIVE
  return SIMPLE if simple else STOCK


def _stored_recovery_mode(params) -> int | None:
  # A bounded raw read distinguishes absent files from malformed integers,
  # including noncanonical values accepted by native integer conversion.
  get_path = getattr(params, "get_param_path", None)
  if get_path is not None:
    try:
      with open(get_path(PARAM), "rb") as stream:
        raw = stream.read(2)
    except FileNotFoundError:
      return None
    except OSError:
      return STOCK
    return parse_recovery_mode(raw) or STOCK
  value = params.get(PARAM)
  return None if value is None else parse_recovery_mode(value) or STOCK


def _read_legacy_switch(params, key: str) -> bool:
  try:
    return bool(params.get_bool(key))
  except Exception:
    return False


def _read_legacy_recovery_mode(params) -> int:
  return legacy_recovery_mode(
    simple=_read_legacy_switch(params, LEGACY_SIMPLE),
    soft=_read_legacy_switch(params, LEGACY_SOFT),
  )


def read_recovery_mode(params) -> int:
  stored = _stored_recovery_mode(params)
  return _read_legacy_recovery_mode(params) if stored is None else stored


def migrate_recovery_mode(params) -> None:
  # Called before manager materializes the default 0. An explicit 0 is authoritative.
  if _stored_recovery_mode(params) is None:
    mode = _read_legacy_recovery_mode(params)
    if mode != STOCK:
      params.put_int(PARAM, mode)
