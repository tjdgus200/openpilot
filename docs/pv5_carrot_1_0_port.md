# PV5 on Carrot 1.0 — experimental integration branch

**For PC review only. Do not install, flash, or use on a vehicle.**

## 2026-12-24 Carrot integration

Reviewed carrot-wip from 7df9db863f through 37aecf1c6f against PV5 c4495e2384.
Parallax V4.2.14 and NOO use their matching runtime indexes. The nine existing
PV5 live USB choices, installed-model checks, and restart rules are retained.
Existing PV5 message IDs are reserved for older logs. The new optional lane
assist defaults off. No C4 research collection or upload is enabled.

The PV5 longitudinal preview uses the existing engagement policy. At low speed
it can advance an eligible automatic request when an observed lead is braking.
The extra transition deceleration is limited to 0.35 m/s² for up to 0.30 s.
The queue adjustment requires lead response 5, the shortest following setting,
and a persistent rolling radar lead. It can reduce the soft reference by up
to 0.5 m, with a second solve if predicted margins are insufficient. It does
not change the configured standstill target. These bounds are software
parameters. They do not establish the actual stopping gap or braking comfort.

Driver steering intervention, lane change cancellation, and the C3/C3X visual
indications have PC fixtures. The signal overlay is display only. Vehicle,
EPS, brake, camera, real-time inference, and Android hardware tests remain open.

## PV5 USB model changes within a boot

On a supported PV5 with a ready USB Jetson, select an installed model in
the model library. The eight HVAC releases and the Impala extension use
the same common host bytes. Each model requires its own reviewed index.
Impala uses the public commaai ONNX checkpoint 0468a55e at step 24576.
It is optional and does not change the default or existing saved selection.
The first installation still requires the paired USB boot update. The two Springbock
Parallax variants and changes to the host software use the existing boot
procedure. The selection is also saved for the next boot. A boot-local
request never rewrites a signed host pin or the active boot manifest.

A model change has no speed or standstill requirement. It waits for fresh
camera and vehicle data, a valid calibration, inactive SCC and AEB, and
disengaged lateral and longitudinal controls. The comma must publish valid
internal predictions before the USB owner can ask the Jetson for the
selected graph. The Jetson reuses the cached plan or rebuilds from the
SSD copy of the graph. A rebuild can delay USB display and blinker updates.
The active plan cache is bounded. A missing graph requires the usual
provisioning procedure. A failed load leaves inference on the comma.

The USB owner compares the full model specification, runs ten reset
inferences and checks the resident engine status. The comma checks the
new contract and control state again before publishing a live candidate.
Until the first valid publication the UI distinguishes the pending target
from the running model. KR v8 switches reject maps rendered for the old
heading. Fault recovery keeps the existing rejoin gate.

The PC tests exercise real release pins and simulate camera, control,
storage and USB transitions. They do not verify real-time deadlines,
vehicle readiness, physical storage contents or device behavior.

## Parallax 4.1.2 update

Based on b29789bd8c, this update incorporates all three carrot-wip
commits from be96b293a3 through 7df9db863f2e1fd9f448a0ceb8684194e6a5e661.
Both standard Springbock and NOO v8 now use the 4.1.2 head and their
respective signed Jetson release manifests. The 4.1.1 peer capabilities
are rejected for these profiles. Keep the separate PV5 USB pins, model
selection, warm-up cancellation and existing steering limits.

The head uses new weights with the same input and output shapes. Training
included more takeovers and corrections to side-image brightness and
blinker inputs. The model card warns about long waits for crossing traffic,
missed lane changes and excessive steering at launch. Neither the training
changes nor the PC checks establish an improvement in driving behavior.

A separate CPU bench fed both heads the same 12 synthetic inputs across
base, side video, audio and past-grid cases. Both matched their own
reference outputs. All 12 forecasts changed, with a maximum absolute
difference of 0.145 m/s² in the raw acceleration prediction. This
comparison precedes planning, command limits and vehicle response.

## Parallax handoff to PV5 camera SCC

The PV5 controller kept applying the old Carrot Cruise coasting or fixed
deceleration after manual Parallax took over. Match carrot-wip be96b293a3
by bypassing that calculation only while longitudinal control and Parallax
are both active. Preserve the original path on exit, stale flags without
longitudinal control, pedal overrides, jerk limits and user settings.

At 15 m/s, six fixed-input PC cases compared ACCMode, aReqRaw, aReqValue
and StopReq before packing. Against the same upstream inputs, mismatches
fell from 150 of 300 frames to zero. A separate CAN pack/decode regression
covers default coasting, fixed deceleration, ATC, overrides and handoff.
Eighteen steering cases exercise the three PV5 lateral modes, manual and
automatic sections, stale plans and a temporary steering fault. The
steering fixture uses the angle controller with a stub longitudinal PID.
No steering logic changed. These checks do not measure vehicle response.

The targeted Linux PC run passed 6,288 tests and 519 subtests. The web
suite passed 933 tests. The isolated control fixture now loads the production fault inhibitor, fixing
66 name errors. Baseline and candidate have the same five other failures
(one Ray pedal tuning expectation and four outdated lateral controller
constructor calls), one torque-buffer test import error and one skipped
JetLink reference comparison. This run did not include road-log replay
or a full device build.

## 2026-12-21 update

The PV5 base is d607e14921de2ce57bbdf5ffb750b5048a09dfbf. This update
integrates the 17 carrot-wip commits from the original port through
be96b293a34a97c1ec8b6e793913885e0b1da7a2. The original integration notes
and unresolved identification, build and hardware issues remain below.

* The registration-only command now accepts either qualified detached Home
  evidence or the existing stationary Park conditions. It registers the
  separate Park node with SSH disabled. Losing the admitted mode stops login.
  It does not activate remote access, change Home, or grant Park qualification.
* Stock Springbock and its explicit NOO v8 option use the signed Parallax
  4.1.1 profiles. Preserve the default N16 and the independent PV5 USB pins.
  Match both endpoints before use. The PC suite checked signatures and
  negotiation, not installed Jetson binaries. The new head uses 16 past
  vision samples 0.4 seconds apart and blind-spot history. The upstream
  comparison flags worse acceleration agreement near leads and lights,
  possible excessive steering at launch and late unwind after turns.
* Extra mode 3 sections require an active Hyundai KIA_PV5 with openpilot
  longitudinal control, PCM cruise off and explicit readiness. Straight
  departure after a confirmed signal stop may use both axes. Curve and
  stopped-lead approaches use deceleration only. Paired 100-tick PC cases
  checked the 0.35 m/s² additional trim limit, unchanged integral and stop
  handling, and cancellation. These are software tests, not road results.
* The C3X display skips an extra correction only with the matching OS,
  library and a successful calibration in the current service invocation.
* Local regression results were 7,497 Python tests and 599 subtests passed,
  plus 933 web tests. The protocol 3 comparison needs a separate JetLink
  reference checkout and was skipped. Linux PC tests used isolated Params,
  synthetic data, native strip and safety libraries and mocked device APIs.
  No vehicle log replay, device login, vehicle test or installation was performed.

## Initial port

The upstream branch is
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
