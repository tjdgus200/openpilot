# PV5 on Carrot 1.0 — local integration candidate

**PC review only. Do not install or publish this candidate.** The upstream branch is
ajouatom/openpilot carrot-wip at 683732e118dd280a1ee40b8b84d94c2862a55911.
The donor is tjdgus200/openpilot carrot-nav-pv5 at 0679c6c76986eb22c3927be072059b2ed069ec6c.
The 2026-12-18 porting inventory predates both revisions.

## Compatibility decisions

* Keep upstream AGNOS selection, both tici-family manifests and the updater.
  TICI uses 19.8-carrot-bt1, TIZI and MICI use 20.8-carrot-bt1. Verify the
  inactive slot before dependency work. Retain the PV5 build recovery path.
  No device, image write or reboot was involved. An image URL check returned
  HTML where an xz response was expected. Confirm signed downloads before use.
* Preserve PV5 wire ordinals. Upstream additions with collisions use new tags.
  Legacy log readers, mixed installations, native consumers and generated bindings
  must be checked together before rollout. Existing binaries are donor artifacts.
* Preserve upstream Parallax cruise and model paths. Keep the PV5 selectors
  separate from Parallax and preserve the vehicle-fault inhibit. Stock Springbock
  and PV5 Springbok share tensor metadata. Their launch profiles and release
  pins are distinct. Test actual pairing, profile selection, HUD metadata,
  memory and inference deadlines on the intended hardware before release.
* Only identified real PV5s use the separate Hyundai controller and state
  implementations. The camera SCC + openpilot longitudinal configuration uses
  a new experimental safety model hyundaiCanfdPv5 (35). This requires a matching
  firmware build. Never substitute the old queue bit 32768, which now means
  blinker Kick. Neither 1024 nor retired 4096 carries a queue request. The
  dedicated model keeps the common Hyundai receive, transmit and relay checks.
  Verify model ID allocation, firmware signatures, bus behavior, FCA camera
  priority, stop and driver intervention on a bench. No binary was flashed.

## PC evidence and release blockers

The stock and candidate focus suites each passed 468 checks. Candidate safety
tests passed 522, model and startup tests 420, PV5 behavior tests 992, and
control tests 2061 with 2 skipped. Fixture-based tests use isolated Params,
an IPC bootstrap and PC-built native hooks. Subtests are excluded from counts.
Synthetic steering tests do not measure EPS response or establish road safety.

Two settings assertions remain open. The upstream short-description convention
conflicts with existing Korean PV5 descriptions. Upstream VehicleNaviCurve
keys remain despite the PV5 removal assertion. Review the actual navigation
consumers and visibility for each vehicle. The Windows web run passed 930
tests. Its unavailable NumPy projection check matched the reference in Linux.

Before deployment complete all 64 feature reviews, including unrelated-car
parity, the full build and device-specific checks. Replay recorded cases across
the lead, planning, actuation, Panda and warning chain. Validate the actual
camera feeds, graphics, storage and paired Jetson packages. Do not infer
compatibility from source presence or fixture results alone.

The separate Hyundai fingerprint suite reported 16 failures on both stock
and the candidate, with 4 passes, 2 skips and 406 passing subtests per run.
With a fixed Python hash seed the failure messages match after normalizing
the generator address. These failures remain unresolved on both revisions.
The settings-only comparison was 63 passes on stock and 83 passes plus the
two failures above on the candidate. Suite membership differs.
