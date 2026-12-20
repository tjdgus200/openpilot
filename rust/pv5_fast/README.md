# PV5 optional Rust kernels and JetLink transport

## Managed PV5 installation

Carrot Web → PV5 → Rust acceleration saves `Pv5RustFast` (default OFF) immediately. The current boot's choice stays in shared memory across manager restarts and USB reconnects. Reboot comma while parked to apply the last saved choice. Manager checks the persisted PV5 identity and the bundled AArch64 library before preparing workers. A missing identity on the first boot requires a later reboot. No compiler or package manager runs on the car. The paired Jetson host receives the same library with the normal model-specific parked USB update. Its session opts in on a compatible USB HELLO and resets on disconnect. Older hosts cannot confirm acceleration. Keep private offline model caches local.

Reload the settings page to refresh JetLink status. Check each device separately. An ON request, a loaded library and a successful native call are distinct states. Counts sample completed JetLink operations, not frames, control cycles or all UI kernels. They may reset at process or session changes. A stale or absent report cannot demonstrate current acceleration. Fallback preserves the existing implementation when a library is unavailable. PC replay and AArch64 emulation do not validate physical USB, timing, driving or braking.

The packaged binary is built from this directory with the following cross-build steps. Update the loader size and SHA-256 together when rebuilding, and verify the exact artifact in every host archive.

```sh
rustc --edition=2021 --crate-type staticlib --target aarch64-unknown-linux-gnu -C opt-level=3 -C relocation-model=pic rust/pv5_fast/src/lib.rs -o libpv5_arm.a
printf '%s\n' '{global: pv5_*; local: *;};' > exports.map
zig cc -target aarch64-linux-gnu.2.31 -shared -s -funwind-tables -Wl,--gc-sections -lunwind -Wl,--version-script=exports.map -Wl,-soname,libpv5_fast.so -o libpv5_fast.so -Wl,--whole-archive libpv5_arm.a -Wl,--no-whole-archive -ldl -lpthread -lm -lrt -lutil -Wl,-z,defs
```

## Scope

| Path | Work moved or avoided | Existing owners |
|---|---|---|
| UI startup | Import only the selected layout after opening the window, even with Rust off | Python layout and alert loop |
| Comma path | Two-stage interpolation of xyz, including repeated x nodes | Camera transforms, clipping and draw calls |
| HUD | Event Base64 encoding only | Cereal ownership, decode, timestamp framing, snapshot JSON, priority, expiry, rate and size policy |
| JetLink | Input fields, image cast, map coding, input finite checks, header and padding, request framing, host prefetch bounds, Unix stream IPC, FunctionFS vectored I/O and Linux AIO reads and writes | Python session, chunk reassembly, response validation, control messages, descriptor transfer, USB ownership, libusb callbacks, CRC via zlib, model selection and TensorRT/CUDA |
| Navigation | Oversized route selection using ties-to-even rounding | Source choice, projection and speed planning |

This candidate uses ABI 3. The loader rejects the earlier experimental ABI. Receive reassembly, inference reply copy and validation, HUD Base64 decoding, HUD frame packing and reading, web asset JSON and cluster strip generation retain their original implementations. The former display experiment switches have no effect. The regression suite checks that the excluded native symbols are absent.

The native functions use a C ABI. They share a process with their Python callers. An invalid pointer or native crash can terminate that process. Use only a trusted build. No process isolation or road qualification is implied. Environment overrides are for isolated PC tests. Managed startup discards the custom library path.

Missing, disabled or incompatible libraries preserve the existing Python or C path. A failure after native I/O begins is propagated without replay. The owner must serialize send, poll and close, and stop the reader before cleanup. A writer's reusable pre-framing buffer is separate from AIO-owned slots. The kernel owns those slots until the matching completion or successful destruction. The device graph staging callback takes precedence over the CPU cast. Startup reporting tolerates a missing progress callback so a manifest failure retains its original error.

## PC reproduction

From the repository root with a recent Rust toolchain, a C compiler, project Python dependencies, Linux shared memory and a separate official JetLink reference checkout. Build artifacts stay local. The reference used for the compatibility check was `4fc882e856374e70d81b66e6a8e8d687246007a4`. Use a disposable test environment. Python must provide the kernel seal constants. The PC run used the same Linux system Python's constants for a venv missing them.

```sh
export PYTHONPATH="$PWD:$PWD/third_party/jetlink:$PWD/tools/jetlink:$PWD/opendbc_repo"
export JETLINK_REFERENCE_ROOT="$PWD/../jetlink-main"
export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
D=rust/pv5_fast
cargo test --offline --manifest-path "$D/Cargo.toml"
cargo build --release --offline --manifest-path "$D/Cargo.toml"
rustc --edition=2021 --crate-type staticlib -C opt-level=3 -C relocation-model=pic "$D/src/lib.rs" -o "$D/target/libpv5_pc.a"
export PV5_RUST_STATIC="$PWD/$D/target/libpv5_pc.a"
export PV5_RUST_LIB="$PWD/$D/target/release/libpv5_fast.so"
export PV5_RUST_FAST=1 PV5_RUST_AIO=1
python -m pytest --rootdir=. -o addopts= -p no:cacheprovider --noconftest -q $(cat "$D/tests/regression.txt") "$D"/tests/*_test.py
PV5_RUST_FAST=0 python "$D/bench.py"
python "$D/bench.py"
unset PV5_RUST_FAST PV5_RUST_AIO
python -m pytest --rootdir=. -o addopts= -p no:cacheprovider --noconftest -q $(cat "$D/tests/regression.txt")
```

`PV5_RUST_FAST` defaults off. The AIO switch selects the Rust backend only for transport modes already admitted by JetLink. Each process binds once at import. For the Windows-hosted cross-build, the Linux shared object was linked from the optimized PIC static archive with global symbols restricted to `pv5_*`. The ARM smoke test in `tests/armcheck.c` runs against a linked AArch64 shared library. Linux AIO ownership and fault cases were run on x86-64. The ARM check uses a Unix socket pair and synthetic buffers.

To replay a private archive, use `python rust/pv5_fast/tests/archive_check.py ARCHIVE_DIRECTORY` with the native switch enabled. Requires the existing replay tools, capnp and zstandard. It selects the most recent 120 complete rlog entries and writes aggregate counts only. It compares modelV2 paths and periodically encodes and reassembles recorded event bytes in a synthetic request. Logs do not contain the original USB stream or validate GPU inference.

## Additional integration checks

The 31 files in `tests/regression.txt` cover 961 existing checks. Native configuration adds 35 checks, including 14 Rust writer fault cases using the existing syscall harness. Three Rust unit tests run separately. For the additional 56 integration cases, build the original msgq and params_pyx extensions and use disposable offroad parameters. Do not point these tests at a real device parameter store.

```sh
export PARAMS_ROOT="$(mktemp -d)"
python -c "from openpilot.common.params import Params; p=Params(); p.put_bool('IsOffroad',True); p.put_bool('IsOnroad',False)"
python -m pytest --rootdir=. -o addopts= -p no:cacheprovider --noconftest -q tools/jetlink/test_auto_transport.py openpilot/selfdrive/carrot/tests/test_carrot_navi_route_bridge.py openpilot/selfdrive/carrot/server/tests/test_asset_manifest.py
```

On this PC, the latest 120 log segments contained 119 with usable 33-point paths. All 138,559 sampled paths matched the NumPy reference with zero observed coordinate difference. The 6,954 recorded-event round trips passed. Linux regular-file AIO covered deferred writes, read order, EOF, partial reads, and buffer reuse. The simulated writer covered reordered, truncated, stale and failed completions, late errors, timeouts and failed destruction. The paired CUDA graph test uses simulated GPU memory. The selected layout test checks the Python branch, with no native window.

## Measurements

The synthetic benchmark reports process CPU microseconds per call and p95 elapsed microseconds. Each backend ran in a separate process, 16 warm-up calls and 500 timed iterations per case, three sets. The comparison uses the on/off switches on the same source tree. The image is 2 × 6 × 128 × 256 bytes, the map is 256 × 256 and the reply contains 6,500 floats. The CPU cycle includes preparation, map packing, chunk framing and reconstruction, map expansion, image casting and output validation. It excludes socket waits, USB transfers, GPU inference and display rendering. A second baseline uses the existing C image converter.

| Linux PC median CPU time in µs | Existing path | Filtered candidate |
|---|---:|---:|
| JetLink cycle with NumPy baseline | 558.93 | 315.63 |
| JetLink cycle with C cast baseline | 400.07 | 323.84 |
| Input preparation | 20.72 | 19.88 |
| Map packing | 33.54 | 31.60 |
| Map expansion | 17.21 | 10.10 |
| Transmit preparation | 88.44 | 69.01 |
| Image conversion from NumPy | 199.20 | 55.13 |
| UI interpolation | 5.99 | 3.31 |
| HUD Base64 encoding | 11.97 | 7.08 |
| Navigation, 20,000 to 4,096 points | 412.28 | 97.45 |

The earlier experimental build increased CPU time for reassembly by 11.3%, reply checks by 18.2%, HUD decoding by 16.5%, HUD framing by 136.9% and web manifest generation by 656.1%. Cluster strip tests were mixed, including a 0.97× result. These implementations have been excluded. Unchanged controls in the new benchmark use identical code in both runs. For example, the same NumPy reply check measured 2.33 and 2.72 µs. Small differences are inconclusive. Input preparation p95 wall time was 23.02 and 23.12 µs. The benchmark does not establish target performance for USB, IPC or AIO.

The Linux suite passed 1,052 checks with native kernels and AIO selected and 1,017 baseline checks with the native switch off. Three Rust unit tests and the AArch64 QEMU smoke check passed. Startup memory and physical frame rates were not measured. Before activation, verify host and device package contents, actual model pair, alert latency, frame identity, recurrent state, watchdog behavior, USB disconnect/reconnect, temperature, CPU and RSS on isolated hardware.

## Shared hosts and update blocks (2026-12-18)

ABI 3 retains the previous entry points. New symbols are optional. The HUD
checks a fresh native publisher indication before opening the display and
while receiving snapshots. It uses the packaged library for the alpha bounds
and recoloring of RGBA icons. A display opened before a usable snapshot
keeps the icons it already loaded. This change does not force a reload.

With the same opt-in, the comma sender reads each update block into a reusable
buffer with its USB index and absolute offset. Synchronous acknowledgements
bound the lifetime of each view. The sender verifies the shared host and
model hashes before transmission. Native read errors abort the transfer.
The receiver still verifies the completed files before registration.
Python retains policy, authorization, retries, release checks and the display
loop. TensorRT and CUDA still execute the model. No physical performance
claim follows from the PC tests. See tools/jetlink/USB_SHA256_KO.md.
