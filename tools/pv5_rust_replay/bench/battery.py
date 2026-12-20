from types import SimpleNamespace
import struct
from hud_battery import BatterySweeps

CELL_MISSING = 0xFFFF
SIZE = 340
TEMP_MISSING = -(1 << 31)


def run(frames,emit=True):
    """Run the checked-in PV5 BatterySweeps reference over parsed frames.

    Record layout (340 bytes): ts:u64, addr:u32, valid:u32, 12*i32 scalar
    fields, 108*u16 cell mV, 15*i32 module centi-C. All little-endian.
    """
    out = bytearray()
    sweep = BatterySweeps(0.0)
    cells = [CELL_MISSING] * 108
    temps = [TEMP_MISSING] * 15
    for ts, addr, bus, data in frames:
        if bus != 0 or addr not in (0x215, 0x235, 0x2FA, 0x15D, 0x145, 0x25A):
            continue
        ns = int(ts)
        frame = SimpleNamespace(src=int(bus), address=int(addr), dat=bytes(data))
        event = SimpleNamespace(logMonoTime=ns, valid=True, can=[frame])
        sweep.consume(event, ns / 1e9)
        if not emit:
            if sweep.temp_sample:sweep.fresh_temperature_source(ns/1e9)
            continue
        values = [None] * 12
        if sweep.cell_sample:
            values[0] = int(round(sweep.cell_delta_mv))
            cells = [int(round(v * 1000)) for v in sweep.cell_sample[0]]
        if sweep.temp_sample:
            vals, _, _ = sweep.temp_sample
            if sweep.fresh_temperature_source(ns / 1e9):
                values[1] = int(round(max(vals) * 100))
                values[2] = int(round(min(vals) * 100))
            temps = [int(round(v * 100)) for v in vals]
        scalar = sweep.scalar_samples
        for i, name, scale in ((3,'can_soc_235_percent',10),(4,'can_soc_2fa_percent',10),
                               (5,'can_pack_power_kw',1000000),(6,'can_regen_limit_kw',100),
                               (8,'drive_cooling_temp_c_est',10),(9,'compressor_rpm_est',1),
                               (10,'pack_heater_kw_est',10),(11,'coolant_temp_b_c',1)):
            if name in scalar:
                values[i]=int(round(scalar[name][0]*scale))
        if sweep.coolant_sample is not None:
            values[7] = int(round(sweep.coolant_sample[0] * 100))
        mask = sum(1 << i for i, v in enumerate(values) if v is not None)
        packed = [-(1 << 31) if v is None else v for v in values]
        out.extend(struct.pack('<QII12i108H15i', ns, addr, mask, *packed,
                               *cells, *temps))
    return bytes(out)
