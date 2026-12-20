# PV5 model mode with speed enforcement and Park View exit

## Longitudinal mode 5

On an identified active PV5, choose 추가 기능 → 가감속 → 가감속 선택 모드 →
5 모델 네이티브 + 단속 감속. The default remains 1. No existing choice is
migrated. Both plannerd and controlsd latch the integer at startup and
must agree. Activation requires openpilot longitudinal control.

The base is mode 3, including its normal set-speed limit, availability,
pedal priority, fallback and collision handling. The speed ceiling uses
an independent camera and average-speed enforcement profile.
It uses the existing phone and vehicle navigation settings, safety
factor, approach calculation and gas override, including the configured
rear-camera hold. A separate road limit, school-zone flag, speed bump,
police report, curve or turn request cannot supply this cap. An actual
speed camera in a school zone can qualify. Mode 5 does not select mode 4
moving, distant or stationary approach assists.

For PV5 camera SCC with radar available, mode 5 shares the mode 4
stopped-queue departure checks. At standstill the same measured lead
must open up within 12 m and the existing stopping filter must confirm
departure. The model must predict motion without requesting braking.
Only a fresh, successful non-experimental ACC plan without a stop or
collision veto can supply its current positive launch request while
the model still predicts a near-term stop or asks for zero acceleration.
The selected speed and enforcement ceilings bound both target and PID
output. The one-second handoff rechecks the original track, traffic
signal, conflict and driver conditions. It never stores acceleration.
Normal native control resumes when moving. See [queue departure
conditions](model_native_plus.md) for the shared filters and limits.
This does not guarantee release, obstacle detection or physical braking.

CarrotMan appends modelEnforcementKph and modelEnforcementDecel.
Both reception and publication must be within one second. Absent, old,
disabled or invalid data supplies no cap. No generic desiredSpeed or
mode 4 limit substitution. The ceiling can lower the model request and
PID headroom at the current control tick. It cannot raise acceleration,
override a stronger brake request, start or engage the vehicle. It does
not change the driver's saved speed. The additional deceleration ceiling
uses the existing configured approach rate bounded at 2 m/s². It is an
experimental profile, with no guarantee of event detection or speed at
the camera.

## Park View lifecycle

When the existing Park View admission expires, revoke its grant and
signal only the isolated viewer. Its status, image, networking and audio
workers run in that process. Recheck exit on the existing manager poll
and clear the camera request again after exit, covering a final write
racing with revocation. Do not grant another session before retirement.
Normal driving supervision continues without waiting for the viewer.
The driving camera, driver monitoring and memory warning thresholds are
unchanged. This addresses a shutdown race. It does not establish that
Park View caused a specific memory warning.

PC coverage includes native driving parity outside queue starts, mixed sources, stale
data, driver priority, vehicle bounds and manager handoff with simulated
processes. Hardware memory recovery and driving behavior remain unverified.
