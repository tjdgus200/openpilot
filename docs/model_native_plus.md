# Model Native Plus (longitudinal mode 4)

Select 추가 기능 → 가감속 → 가감속 선택 모드 → 4 모델 네이티브 플러스.
The setting is read at startup by plannerd and controlsd. Both must agree. The
default stays 1. This experimental mode requires openpilot longitudinal control
on a real, non-passive car. It neither selects steering nor changes vehicle
admission, driver override, controls engagement, CAN transmission or Panda.

## Selection

The baseline is mode 3's model acceleration and stop flag with its existing
speed ceiling, freshness, controller and downstream bounds. Use present ego
speed to neutralize velocity feedforward error. A healthy background plan
is still required. Positive acceleration is inhibited while requalifying,
during holds, forced deceleration or collision warnings. Driver pedal paths
retain their normal priority. Mode 4 does not enable DEC or fusion mode 2.
Existing independently enabled vehicle safety restrictions continue to apply.

1. Stop and go. Keep the planner stop veto. At up to 5 m/s, a selected lead0
   within 12 m moving at most 0.30 m/s can lower the model request using the
   plan's target and speed. At rest both model and plan must support departure.
   For a queue, require the same measured radar identity, positive relative
   and absolute lead velocity, and the original stopping filter's departure
   evidence. The filter uses a stable 0.20 s hold, 0.15 m range opening and
   at least 0.10 s of positive opening. A 1 s handoff bridges the transition
   out of stopping only while the same lead keeps opening. A lost, replaced,
   unmeasured or ambiguous queue lead may require driver intervention. The
   planner's radar ACC departure evidence is unavailable in blended mode.
2. Navigation. Publish an independent speed profile using the existing enabled
   camera, section, bump, school and qualified road-limit candidates. Do not
   copy turn, map curve, ATC or generic desired speed into this cap. Respect the
   gas override, require reception and publication age at most 1 s, and only
   lower driver set speed. Bound the additional demand by the configured
   approach rate and 2 m/s². Keep stronger model deceleration.
3. Far preview. Only on PV5 with front tracks enabled (1 through 3), mode 4
   selects the preview without requiring mode 1's separate opt-in. Retain the
   cruise, driver, lane, fault, freshness, conflict and selected-lead exclusions.
   Require at least 10 m/s ego speed. Acquire at 120 to 160 m and follow down to
   80 m. Use the existing measured-point admission (VALID_CNT > 10 or a current
   intact VALID 2 observation with a positive count) and same-lane values 1 or
   2. These fields are independent. Early tracking is local to the preview.
   The radar interface and the primary lead are unchanged.

   A stationary or slower moving object must close at least 2 m/s. Require
   0.5 s of continuity, state 2, substate 3, no misses and either three
   consistent weak vision matches (probability 0.10 to below 0.40, aligned
   position and speed) or 0.5 s of consistent contracting corner ranges to
   reduce positive headroom. Negative acceleration additionally requires
   0.5 s of continuous quality and corroboration. For distance d in metres
   and positive closing speed u in m/s, the trial target is
   −min(0.5, u² / (2 × (d − 5.5))) m/s². Ramp the preview ceiling at up to
   1 m/s³ with a 0.05 m/s² maximum step. Release signed braking when evidence
   is lost. Faults and ordinary lead handoffs reset the preview. Keep the
   shadow MPC ceiling nonnegative. The signed ceiling only limits the native
   request. It never commands a stop or start. This is no guarantee of
   stopping distance, comfort, or correct detection.

## PC evidence and limits

The unit tests use synthetic inputs, controller code and SCC field capture
with a substitute packer. They do not exercise the native optimizer or ECU.
A retrospective check used 1,388 archived segments, including a taxi control.
13 lacked unambiguous vehicle configuration and 194 lacked plans. Of 1,368,640
time-aligned valid Carrot samples, 111,786 eligible samples had a complete
32-slot reconstruction for the preview test. With fixed 1 m/s² headroom,
3,790 candidate frames and 52 weak matches produced no qualified intervention.
This gives no positive real-world evidence for the new braking profile.

In 41 previously observed same-lead departures, the isolated stationary
filter and target selection allowed 39 departures on recorded inputs. One
lacked positive model agreement and another lacked confirmed range opening.
This fixed-input comparison cannot predict later motion. No full closed-loop,
vehicle, sensor, brake or hardware validation has been performed. All new
numerical thresholds are PC trials. Leave the default unchanged.
