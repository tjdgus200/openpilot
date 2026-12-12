from binascii import crc_hqx
from pathlib import Path
import sys
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hud_battery as h


def make_frame(address, *, hvac_byte=129, blower_stage=2, ambient_raw=100, load_index=13, good_crc=True):
  data = bytearray(32)
  data[2] = 1
  if address == 0x145:
    data[5] = hvac_byte
    data[21] = ambient_raw
    data[27] = (blower_stage & 0x07) << 2
  elif address == 0x31A:
    data[21] = load_index & 0x0F
  crc = crc_hqx(bytes(data[2:]) + address.to_bytes(2, "little"), 0) ^ 0x9F5B
  data[:2] = (crc if good_crc else crc ^ 1).to_bytes(2, "little")
  return SimpleNamespace(address=address, src=0, dat=bytes(data))


def send(sweeps, stamp, *frames):
  event = SimpleNamespace(logMonoTime=int(stamp * 1e9), valid=True, can=frames)
  sweeps.consume(event, stamp)


def test_opt_in_climate_decode_valid_candidates_and_crc():
  sweeps = h.BatterySweeps(99.0)
  sweeps.climate_enabled = True
  send(sweeps, 100.0, make_frame(0x145, hvac_byte=129, blower_stage=3, ambient_raw=100),
       make_frame(0x31A, load_index=13))
  assert sweeps.fresh_climate_samples(100.0) == {
    "pv5_hvac_on": (False, 100.0),
    "pv5_blower_stage": (3, 100.0),
    "pv5_ambient_c": (10.0, 100.0),
    "pv5_blower_load_index": (13, 100.0),
  }
  # Bad CRC frames do not refresh an otherwise valid source timestamp.
  send(sweeps, 100.02, make_frame(0x145, hvac_byte=133, blower_stage=5, ambient_raw=101, good_crc=False))
  assert sweeps.climate_samples["pv5_hvac_on"] == (False, 100.0)
  # Reserved/invalid fields inside a valid frame also keep the last good
  # value and original receive time instead of erasing it or refreshing it.
  send(sweeps, 100.04, make_frame(0x145, hvac_byte=0, blower_stage=6, ambient_raw=255),
       make_frame(0x31A, load_index=14))
  assert sweeps.climate_samples["pv5_hvac_on"] == (False, 100.0)
  assert sweeps.climate_samples["pv5_blower_stage"] == (3, 100.0)
  assert sweeps.climate_samples["pv5_ambient_c"] == (10.0, 100.0)
  assert sweeps.climate_samples["pv5_blower_load_index"] == (13, 100.0)
  assert sweeps.fresh_climate_samples(100.18)["pv5_hvac_on"] == (False, 100.0)


def test_invalid_codes_timeout_and_non_opt_in():
  sweeps = h.BatterySweeps(99.0)
  sweeps.climate_enabled = True
  send(sweeps, 100.0, make_frame(0x145, hvac_byte=133, blower_stage=5, ambient_raw=100),
       make_frame(0x31A, load_index=14))
  assert sweeps.climate_samples["pv5_hvac_on"] == (True, 100.0)
  assert sweeps.climate_samples["pv5_blower_stage"] == (5, 100.0)
  assert "pv5_blower_load_index" not in sweeps.climate_samples
  send(sweeps, 100.02, make_frame(0x145, hvac_byte=0, blower_stage=6, ambient_raw=255))
  assert sweeps.climate_samples["pv5_hvac_on"] == (True, 100.0)
  assert sweeps.climate_samples["pv5_blower_stage"] == (5, 100.0)
  assert sweeps.climate_samples["pv5_ambient_c"] == (10.0, 100.0)
  assert sweeps.fresh_climate_samples(101.01) == {}

  disabled = h.BatterySweeps(99.0)
  send(disabled, 100.0, make_frame(0x145, hvac_byte=133, blower_stage=2), make_frame(0x31A, load_index=12))
  assert disabled.climate_samples == {}
  assert 0x31A not in disabled.broadcasts
  assert "compressor_rpm_est" in disabled.scalar_samples  # existing frame path remains active
