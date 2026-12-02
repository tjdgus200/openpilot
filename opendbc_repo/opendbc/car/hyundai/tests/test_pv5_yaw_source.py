from binascii import crc_hqx

import pytest

from opendbc.car.hyundai.pv5_yaw_source import Pv5YawSource


BASE = 5_000_000_000
PERIOD = 10_000_000


def yaw_frame(counter, raw_yaw=32768, *, source=0, corrupt=False):
  payload = bytearray(32)
  payload[2] = counter
  payload[8:10] = raw_yaw.to_bytes(2, "little")
  checksum = crc_hqx(payload[2:] + b"\x4a\x00", 0) ^ 0x9F5B
  payload[:2] = (checksum ^ int(corrupt)).to_bytes(2, "little")
  return 0x04A, bytes(payload), source


def update(yaw, packets):
  clock = packets[-1][0]
  yaw.update(packets, max(stamp for stamp, _ in packets), clock)


def seed(yaw):
  update(yaw, [(BASE + i * PERIOD, [yaw_frame(counter, 33168)]) for i, counter in enumerate((254, 255, 0))])
  return BASE + 2 * PERIOD


def test_yaw_sign_counter_wrap_freshness_and_requalification():
  yaw = Pv5YawSource()
  now = seed(yaw)
  assert yaw.read(now) == pytest.approx(2.0)
  update(yaw, [(now + PERIOD, [yaw_frame(1, 32368)])])
  now += PERIOD
  assert yaw.read(now) == pytest.approx(-2.0)
  assert yaw.read(now + 60_000_000) == pytest.approx(-2.0)
  assert yaw.read(now + 60_000_001) is None
  update(yaw, [(now + 70_000_000, [yaw_frame(2)])])
  assert yaw.read(now + 70_000_000) is None


@pytest.mark.parametrize("fault", ["crc", "dlc", "duplicate", "gap", "invalid_raw", "implausible", "frozen"])
def test_bad_packet_revokes_and_later_good_batch_cannot_requalify(fault):
  yaw = Pv5YawSource()
  now = seed(yaw)
  bad_stamp = now + PERIOD
  frame = yaw_frame(1)
  if fault == "crc":
    frame = yaw_frame(1, corrupt=True)
  elif fault == "dlc":
    frame = frame[0], frame[1][:-1], frame[2]
  elif fault == "duplicate":
    frame = yaw_frame(0)
  elif fault == "gap":
    frame = yaw_frame(29)
  elif fault == "invalid_raw":
    frame = yaw_frame(1, 65535)
  elif fault == "implausible":
    frame = yaw_frame(1, 60000)
  elif fault == "frozen":
    bad_stamp = now

  update(yaw, [(bad_stamp, [frame])] + [(now + i * PERIOD, [yaw_frame(i)]) for i in (2, 3, 4)])
  assert yaw.read(now + 4 * PERIOD) is None
  update(yaw, [(now + 5 * PERIOD, [yaw_frame(5)])])
  assert yaw.read(now + 5 * PERIOD) is None
  update(yaw, [(now + 6 * PERIOD, [yaw_frame(6)])])
  assert yaw.read(now + 6 * PERIOD) == 0.0


def test_equal_timestamp_within_batch_and_future_invalidation():
  yaw = Pv5YawSource()
  update(yaw, [(BASE, [yaw_frame(0), yaw_frame(1), yaw_frame(2)])])
  assert yaw.read(BASE) == 0.0
  update(yaw, [(BASE + PERIOD, [yaw_frame(3)])])
  assert yaw.read(BASE) is None
  assert yaw.read(BASE + PERIOD) is None


def test_other_address_bus_and_tx_echo_do_not_refresh_or_invalidate():
  yaw = Pv5YawSource()
  now = seed(yaw)
  update(yaw, [(now + PERIOD, [(0x04B, b"", 0), yaw_frame(1, source=1), yaw_frame(1, source=128)])])
  assert yaw.read(now + PERIOD) == pytest.approx(2.0)
  assert yaw.read(now + 60_000_001) is None


def test_backwards_read_and_frames_require_requalification():
  yaw = Pv5YawSource()
  now = seed(yaw)
  assert yaw.read(now) == pytest.approx(2.0)
  assert yaw.read(now - PERIOD) is None
  now += 2 * PERIOD
  update(yaw, [(now, [yaw_frame(7)]), (now - PERIOD, [yaw_frame(8)])])
  assert yaw.read(now) is None


def test_can_and_receipt_clocks_are_independent_and_age_is_cumulative():
  yaw = Pv5YawSource()
  receipt = 1_000_000_000
  yaw.update([(BASE, [yaw_frame(0), yaw_frame(1), yaw_frame(2)])], BASE + 50_000_000, receipt)
  assert yaw.read(receipt + 10_000_000) == 0.0
  assert yaw.read(receipt + 10_000_001) is None

  yaw.update([(BASE + PERIOD, [yaw_frame(3), yaw_frame(4), yaw_frame(5)])], BASE + 90_000_000, receipt + 20_000_000)
  assert yaw.read(receipt + 20_000_000) is None

  yaw.update([(BASE + 20_000_000, [yaw_frame(6), yaw_frame(7), yaw_frame(8)])], BASE + 19_999_999, receipt + 30_000_000)
  assert yaw.read(receipt + 30_000_000) is None


def test_boottime_jump_expires_cached_yaw_with_no_new_frames():
  yaw = Pv5YawSource()
  receipt = 1_000_000_000
  yaw.update([(BASE, [yaw_frame(0), yaw_frame(1), yaw_frame(2)])], BASE, receipt)
  assert yaw.read(receipt) == 0.0
  yaw.update([], BASE + 1_000_000_000, receipt + PERIOD)
  assert yaw.read(receipt + PERIOD) is None
