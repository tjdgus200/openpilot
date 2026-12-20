# PV5 on Carrot 1.0 — experimental integration branch

**For PC review only. Do not install, flash, or use on a vehicle.** The upstream branch is
ajouatom/openpilot carrot-wip at 683732e118dd280a1ee40b8b84d94c2862a55911.
The donor is tjdgus200/openpilot carrot-nav-pv5 at 0679c6c76986eb22c3927be072059b2ed069ec6c.
The 2026-12-18 porting inventory predates both revisions.

## Compatibility decisions

* Keep upstream AGNOS selection, both tici-family manifests and the updater.
  TICI uses 19.8-carrot-bt1, TIZI and MICI use 20.8-carrot-bt1. Verify the
  inactive slot before dependency work. Retain the PV5 build recovery path.
  The PC manifest checks below supersede the earlier URL probe that returned HTML.
  No device was accessed and no image was written to a device.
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

* Select the PV5 navigation service and route synthesizer for an identified
  PV5. Retain upstream guidance, route and turn-speed preview, command tracking
  and stock navigation settings on the default path. Filter the settings
  catalog for PV5. Keep the disabled optional cluster renderer disabled.
* Include the PV5 safety model in the existing H7 Hyundai CAN handoff condition.
  This does not demonstrate correct timing or traffic on an actual bus.

## PC checks on 2026-12-20

The review used isolated Params, a PC IPC bootstrap, native safety hooks and
a compiled CAN extension. There were 5,917 passing cases across the nine
selected suites below. Counts exclude subtests and repeated runs. The native CAN
rerun includes both CCNC counter cases skipped by the Python-only environment.

| Selected PC suite | Passed |
| --- | ---: |
| AGNOS, Parallax, startup and cruise | 468 |
| Hyundai safety and cluster | 522 |
| Model, vehicle fault and startup checks | 420 |
| PV5 Carrot and Hyundai behavior | 1,098 |
| Vehicle controls and related integration | 2,073 |
| System, settings and monitoring | 432 |
| Upstream navigation and route guidance | 711 |
| Maps, inputs, GPS, cache and firmware version | 146 |
| PV5 navigation | 47 |

The Linux web suite passed 931 cases, including regeneration of the AR
projection fixture. Windows had passed 930 with the remaining case blocked by
missing NumPy. The Linux generator output also matched the saved fixture.
The two previous settings assertion failures were resolved by updating the
Korean descriptions and checking the vehicle-specific catalog.

The Panda H7 and F4 firmware targets built with development signatures.
Cap'n Proto C++ generation succeeded for the vehicle and log schemas.
The two AGNOS manifests reference 14 images. Each download matched its
expected size after unpacking and both manifest hashes. The compressed size
and hash were checked where supplied. This does not verify device boot,
signing trust, on-device checks or a slot transition.

## Open issues

* The separate Hyundai fingerprint suite reported 16 failures, 4 passes and
  2 skips on both the upstream revision and this candidate. The failing cases
  and messages matched after normalizing object addresses under a fixed hash
  seed. This includes a KIA_PV5 platform-code assertion. The underlying
  database and identification issues remain open.
* The host SCons build targeting pandad stopped while loading the missing
  acados dependency. A complete host or target build has not passed.
* Complete the outstanding feature inventory and other-vehicle parity checks.
  Replay recorded cases across the lead, planning, actuation, Panda and warning
  chain. Check real camera feeds, graphics, storage, paired Jetson packages,
  CAN handoff and physical interventions on suitable hardware before rollout.
  PC tests do not establish road safety or compatibility with installed devices.
