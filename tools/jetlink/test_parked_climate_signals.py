from binascii import crc_hqx
from pathlib import Path
import sys
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hud_battery as h


def make_frame(address, *, hvac_byte=129, blower_stage=2, ambient_raw=100,
               load_index=13, recirc_code=2, good_crc=True, size=32, src=0):
  data = bytearray(size)
  if address == 0x145 and size == 32:
    data[5] = hvac_byte
    data[8] = 1 if hvac_byte == 133 else 0
    data[21] = ambient_raw
    data[27] = (blower_stage & 0x07) << 2
  elif address == 0x1B0 and size == 32:
    data[21] = ambient_raw
  elif address == 0x31A and size == 32:
    data[16:18] = (1544).to_bytes(2, 'little')
    data[18:20] = (1542).to_bytes(2, 'little')
    data[20] = 126
    data[21] = load_index & 0x0F
  elif address == 0x382 and size == 8:
    data[6] = recirc_code << 2
  if address == 0x382 and size == 8:
    crc = crc_hqx(bytes(data[2:]) + address.to_bytes(2, 'little'), 0) ^ 0x5F29
    data[:2] = (crc if good_crc else crc ^ 1).to_bytes(2, 'little')
  elif size == 32:
    crc = crc_hqx(bytes(data[2:]) + address.to_bytes(2, 'little'), 0) ^ 0x9F5B
    data[:2] = (crc if good_crc else crc ^ 1).to_bytes(2, 'little')
  return SimpleNamespace(address=address, src=src, dat=bytes(data))


def send(sweeps, stamp, *frames, valid=True):
  event = SimpleNamespace(logMonoTime=int(stamp * 1e9), valid=valid, can=frames)
  sweeps.consume(event, stamp)


def test_opt_in_climate_decode_existing_and_additional_fields():
  sweeps = h.BatterySweeps(99.0)
  sweeps.climate_enabled = True
  send(sweeps, 100.0,
       make_frame(0x145, hvac_byte=133, blower_stage=3, ambient_raw=100),
       make_frame(0x1B0, ambient_raw=110),
       make_frame(0x31A, load_index=13),
       make_frame(0x382, recirc_code=2, size=8))
  samples = sweeps.fresh_climate_samples(100.0)
  assert samples['pv5_hvac_on'] == (True, 100.0)
  assert samples['pv5_blower_stage'] == (3, 100.0)
  assert samples['pv5_ambient_c'] == (10.0, 100.0)
  assert samples['pv5_blower_load_index'] == (13, 100.0)
  assert samples['pv5_compressor_running_candidate'] == (True, 100.0)
  assert samples['pv5_cabin_temp_primary_c'] == (15.0, 100.0)
  assert samples['pv5_blower_target_count'] == (1544, 100.0)
  assert samples['pv5_blower_actual_count'] == (1542, 100.0)
  assert samples['pv5_climate_controller_voltage_v'] == (12.6, 100.0)
  assert samples['pv5_recirc_code'] == (2, 100.0)


def test_crc_length_invalid_codes_opt_out_and_freshness():
  sweeps = h.BatterySweeps(99.0)
  sweeps.climate_enabled = True
  send(sweeps, 100.0,
       make_frame(0x145, hvac_byte=133, blower_stage=5, ambient_raw=100),
       make_frame(0x31A, load_index=13),
       make_frame(0x382, recirc_code=1, size=8))
  baseline = dict(sweeps.climate_samples)
  send(sweeps, 100.01,
       make_frame(0x145, hvac_byte=0, blower_stage=6, ambient_raw=255),
       make_frame(0x31A, load_index=14))
  for name in ('pv5_hvac_on', 'pv5_blower_stage', 'pv5_ambient_c', 'pv5_blower_load_index'):
    assert sweeps.climate_samples[name] == baseline[name]
  assert sweeps.climate_samples['pv5_compressor_running_candidate'] == (False, 100.01)
  baseline = dict(sweeps.climate_samples)
  # Existing 32-byte frame CRC validation remains required; malformed sizes
  # and unrecognized recirculation codes cannot refresh existing values.
  send(sweeps, 100.02,
       make_frame(0x145, hvac_byte=129, blower_stage=2, ambient_raw=120, good_crc=False),
       make_frame(0x31A, load_index=14, good_crc=False),
       make_frame(0x1B0, ambient_raw=120, good_crc=False),
       make_frame(0x1B0, ambient_raw=120, size=31),
       make_frame(0x382, recirc_code=3, size=8),
       make_frame(0x382, recirc_code=1, good_crc=False, size=8),
       make_frame(0x382, recirc_code=1, size=7))
  assert sweeps.climate_samples == baseline
  assert sweeps.fresh_climate_samples(101.011) == {}

  disabled = h.BatterySweeps(99.0)
  send(disabled, 100.0,
       make_frame(0x145, hvac_byte=133), make_frame(0x31A),
       make_frame(0x1B0), make_frame(0x382, size=8))
  assert disabled.climate_samples == {}
  assert 0x31A not in disabled.broadcasts
  assert 'compressor_rpm_est' in disabled.scalar_samples


def test_event_admission_and_invalid_event_do_not_refresh_climate():
  sweeps = h.BatterySweeps(100.0)
  sweeps.climate_enabled = True
  frame = make_frame(0x1B0, ambient_raw=100)
  send(sweeps, 99.99, frame)
  send(sweeps, 100.0, frame, valid=False)
  send(sweeps, 100.005, make_frame(0x1B0, ambient_raw=100, src=2))
  assert sweeps.climate_samples == {}
  send(sweeps, 100.01, frame)
  assert sweeps.climate_samples['pv5_cabin_temp_primary_c'] == (10.0, 100.01)
