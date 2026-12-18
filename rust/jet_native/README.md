# Jetson native runtime candidate

This workspace is isolated from the installed services, release builders, selectors and update pins. It is for offline engineering and bench qualification. **Public preview for offline evaluation only. Do not install in a vehicle.** The reference is Carrot PV5 commit `d29895d4244a28adef6ba94276fd2eabe9f1e653`. All eight model identities remain unchanged.

## Public preview

The GitHub prerelease named `pv5-jetson-native-preview-20261218` contains one Linux ARM64 preview for the eight built-in profiles and a source archive with PC tests and synthetic evidence. Verify the archive hashes against SHA256SUMS before unpacking. No model weights or service installer are provided. Keep the previous Python release and its USB pins for the installed system.

On an isolated ARM64 Linux test machine, inspect synthetic data from the extracted preview directory without opening a USB device or a display.

```sh
./bin/jet-display --inspect fixtures/critical.packet 100.03
./bin/jet-display --inspect fixtures/clear.packet 100.03
```

Do not run service, update or panel modes on a vehicle. The released evidence covers offline CPU inference, wire replay and emulation. Hardware timing, live update handover and display parity are still open.

## Runtime split

| Binary | Responsibility | Current limit |
| --- | --- | --- |
| jet-host | One validated engine profile, graph preparation, input conversion, state feedback, synchronous ONNX Runtime C API, USB v2 session, HUD mailbox | GPU provider chain requires a compatible preinstalled ONNX Runtime with TensorRT and CUDA. Linux PC replay is explicitly separate. |
| jet-display | Rust telemetry decoder, expiry and alert priority, Raylib presentation, JPEG and TURZX transport, status and bounded navigation ingress | Live bench mode supports the battery overview with manual brightness and camera off. Camera capture is offline only. |
| jet-update | Local release identities, USB resume and integrity, protected-state checks, parked-state decoding, recovery, activation and rollback | Live request initiation, Wi-Fi setup, automatic staging, startup unit migration and system integration remain open. |

The binaries have no Python runtime dependency. They call native libraries and OS utilities. Python scripts in this workspace are offline test tools. The reference release still uses Python. The common binaries share model-specific profiles instead of embedding weights. Do not use the released Python host archives as native service packages.

The host checks readiness before starting the serving path. HELLO reports the model that was loaded and probed. Each new connection still requires a matching engine selection. A failed selection prevents inference. Device HELLO requires an Orin model string, the runtime package and the release identity. No GPU duration is inferred from host wall time. A missing GPU provider must fail service startup. A successful probe would still need device-side inspection of operator placement, memory use and real deadlines.

## Reproduce the offline comparison

Use a disposable Linux PC environment. Keep the reference checkout, QA inputs and writable results separate. Supply the same eight original ONNX files used by the release, the QA profile folders with their original host.tar.gz and usb_host_sha256_release.json, and the pinned Python modules on PYTHONPATH. The measurement used ONNX Runtime 1.23.2 CPU, NumPy and the reference JetLink graph patcher. Build with a Rust toolchain supporting C string literals and the locked crates. Linux-specific recovery tests use temporary fixtures with root ownership checks. No device or live system services are needed.

* JET_WEIGHTS points to a JSON object mapping the eight profile stems in engine/profiles to original ONNX paths.
* JET_TEST_HOSTS points to the parent of the eight previously packaged profile directories.
* JET_WORK points to a new, dedicated PC scratch directory. The comparison creates large prepared graphs and synthetic frame files.
* JET_BIN_DIR defaults to target/release. Set it to the directory holding the x86_64 Linux binaries for cross-builds. Set JET_TEST_PROFILES to the absolute engine/profiles directory if testing a cross-built suite outside the original checkout.

```sh
cargo fmt --all -- --check
cargo build --locked --workspace --release
cargo test --locked --workspace --release -- --include-ignored --test-threads=1
export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
python3 -B pc/compare.py first
python3 -B pc/graph_check.py
python3 -B pc/interleaved.py
JET_REVERSE=1 python3 -B pc/interleaved.py
python3 -B pc/wire.py
python3 -B pc/summarize.py "$JET_WORK/validation.json"
```

The two passes alternate implementations at each frame on a common core, reversing both the model order and first implementation in the second pass. Each starts with two excluded warm-ups. Frames 0 and 10 reset the state. The synthetic map is blank on frames 4 and 5 for navigation models. Inputs and all feedback tensors are checked with exact hashes. Input preparation plus output validation and feedback are timed separately from synchronous graph execution. Hashing, disk reads, process startup, transport, rendering and display I/O are excluded. Some CPU activity may run on other cores. The two passes repeat the same inputs. They give 96 distinct model-frame pairs and 192 timed observations per implementation.

Wire tests use the released Python packet format against a Rust process through pipes. They include repeated HELLO, wrong model, unselected requests, truncation and nonfinite input. The separate session benchmark compares in-memory v2 framing on Windows using five rounds of 2,000 frames. Neither benchmark measures physical link timing.

## Release gaps

* The production Python path uses a TensorRT implementation with resident device state. This candidate uses ONNX Runtime with a TensorRT and CUDA provider chain. The tested CPU path rotates state buffers without copying. The device path still binds host memory and lacks verified engine-cache reuse. Check provider availability, device-resident state, cold-start duration, FP16 output tolerances, frame loss and end-to-end latency on a dedicated Jetson bench.
* See display/README.md for the supported screen and detailed exclusions. The navigation pump assembles ordered fragments and tracks stream continuity for the battery page with map demand disabled. There is no map decoder or map presentation here. Full camera projection, other pages, brightness automation, display reconnects and production scheduling require further work.
* See update/README.md for the update boundaries. USB reattachment and transaction tests are simulations. No real update, hardware power setting, systemd activation, or rollback was performed. No boot image, production manifest or model release was created.
* The PC checks cover a short deterministic sequence with real weights. They do not establish vehicle behavior, real-world model accuracy, device power or thermal performance, or fitness for use in a vehicle.

Licenses are retained in the individual crates. The standalone display binary has a GPL-3.0-or-later component. Third-party libraries, fonts, runtime binaries and model weights are outside this source workspace.
