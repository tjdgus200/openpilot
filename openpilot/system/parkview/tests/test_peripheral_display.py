from openpilot.system.parkview.status import _groups, _remember_input_power


def readings(peripheral):
  cache = {}
  if peripheral is not None:
    _remember_input_power(cache, peripheral, 10_000_000_000)
  groups = _groups(None, peripheral, {}, 10_000_000_000, cache)
  return [row["value"] for group in groups if group["title"] == "차량 전원" for row in group["items"]]


def test_input_voltage_current_and_their_product():
  assert readings({"voltage": 12745, "current": 567}) == ["12.745 V", "0.567 A", "7.23 W"]
  assert readings({"voltage": 13300, "current": 0}) == ["13.300 V", "0.000 A", "0.00 W"]


def test_missing_or_invalid_input_does_not_produce_watts():
  assert readings({"voltage": 12000}) == ["12.000 V", None, None]
  assert readings({"current": 500}) == [None, "0.500 A", None]
  assert readings({"voltage": float("nan"), "current": False}) == [None, None, None]
  assert readings(None) == []

def test_last_pair_survives_disconnect_and_single_field_refresh():
  cache = {}
  def snapshot(peripheral, seconds):
    now = seconds * 10**9
    if peripheral is not None:
      _remember_input_power(cache, peripheral, now)
    groups = _groups(None, peripheral, {}, now, cache)
    return groups[0]["items"]
  first = snapshot({"voltage": 12000, "current": 500}, 3)
  assert first[2]["value"] == "6.00 W"
  held = snapshot(None, 20)
  assert all("17.0초 전" in row["label"] for row in held)
  partial = snapshot({"voltage": 14000}, 21)
  assert partial[0] == {"label": "전압", "value": "14.000 V"}
  assert partial[2]["value"] == "6.00 W" and "18.0초 전" in partial[2]["label"]
  assert snapshot({"voltage": 14000, "current": 0}, 22)[2] == {"label": "콤마 입력 전력", "value": "0.00 W"}
