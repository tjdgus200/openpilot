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

On a moving PV5 above the CAN FD stop-entry speed, a fresh, selected mode 4
model brake request also caps the actuator command on that control tick.
This covers the transition from PID to the stopping ramp, which uses the
previous output instead of the newly selected feedforward target. Stronger
existing deceleration wins. The temporary cap leaves the ramp history intact
so a brief model request cannot become a persistent stopping command.
Pedals, fallback, standstill, hold, vehicle acceleration limits and SCC jerk
limits retain their existing behavior. The ECU may respond later.

1. Stop and go. Keep the planner stop veto. At up to 5 m/s, a selected lead0
   within 12 m moving at most 0.30 m/s can lower the model request using the
   plan's target and speed. At rest both model and plan normally must support departure.
   For a queue, require the same measured radar identity, positive relative
   and absolute lead velocity, and the original stopping filter's departure
   evidence. The filter uses a stable 0.20 s hold, 0.15 m range opening and
   at least 0.10 s of positive opening. A 1 s handoff bridges the transition
   out of stopping only while the same lead keeps opening. A lost, replaced,
   unmeasured or ambiguous queue lead may require driver intervention. The
   planner's radar ACC departure evidence is unavailable in blended mode.

   PV5 camera SCC with openpilot longitudinal control has one exception at
   standstill. If the model still predicts a short-horizon stop or requests
   zero acceleration, the current Carrot ACC plan can supply the launch
   acceleration, speed reference and jerk. This follows carrot-wip 342659560a
   ACC selection. The existing planner stop veto remains. The model must
   still predict some future motion and must not request braking. The ACC
   trajectory must predict motion and request positive acceleration. Both
   the request and PID output are capped by that acceleration and the
   existing navigation, speed and vehicle limits.

   Require the same opening front track within 12 m, visual support, lead
   following state and no conflicting closer lead, cut-in, cut-out or
   red/mixed signal. Carrot may label the limiting obstacle cruise or lead0.
   Recheck the current inputs throughout the existing one-second handoff.
   Stop borrowing as soon as the native request supports departure, the car
   moves or any check fails. Only if the same front track has opened a
   further 0.15 m over at least 0.10 s can the native request receive its
   own one-second handoff, once. It cannot restart the ACC phase. Recheck
   the launch conditions throughout. No cached acceleration or RES button
   sequences. A negative filtered speed within one step of the four-wheel mean
   (0.03125 km/h divided by four, about 0.00217 m/s) is accepted at a queue
   stop only in Drive with zero raw speed, four zero wheel speeds, actual
   standstill and the original measured front track.
   A lost track, model braking or a missing departure observation may still
   require driver intervention. PC checks cover the real stopping filter,
   selector, LongControl and SCC field calculations with synthetic inputs.
   Fixed-input replay of three standard Carrot queue departures reconstructed
   mode 4 with a successful solve assumed. This does not validate the native
   solver, brake release, driver response or obstacle recognition in traffic.
2. Navigation. Publish an independent speed profile using the existing enabled
   camera, section, bump, school and qualified road-limit candidates. Do not
   copy turn, map curve, ATC or generic desired speed into this cap. Respect the
   gas override, require reception and publication age at most 1 s, and only
   lower driver set speed. Bound the additional demand by the configured
   approach rate and 2 m/s². Keep stronger model deceleration.
3. Far preview. Only on PV5 with front tracks enabled (1 through 3), mode 4
   selects the preview without requiring mode 1's separate opt-in. Retain the
   cruise, driver, lane, fault, freshness, conflict and selected-lead exclusions.
   Require at least 10 m/s ego speed. Normally acquire at a time-aligned
   distance of at least 120 m. Mode 4 can also start at 100 m with a confirmed
   moving front track matched to the current primary camera hypothesis.
   A new match inside 120 m requires that moving camera support throughout.
   Follow the same target down to 80 m. Check all measured
   front slots for the nearest in-path return and conflicts within 12 m.
   Do not skip a nearer conflicting return to select a more distant one.
   Only mode 4 drops the fixed upper acquisition and search cutoffs.
   Mode 1 retains its 160 m acquisition and 172 m conflict scan ceilings.
   Both lane lines and the predicted path must cover the target without
   extrapolation. The current lane grid ends at 192 m and the path can end
   sooner. Use the existing measured-point admission (VALID_CNT > 10 or a current
   intact VALID 2 observation with a positive count) and same-lane values 1 or
   2. These fields are independent. Early tracking is local to the preview.
   The radar interface and the primary lead are unchanged.

   A stationary or slower moving object must close at least 2 m/s. Require
   0.5 s of continuity, state 2, substate 3, no misses and either three
   consistent weak vision matches (below 0.40, aligned position and speed,
   minimum 0.10 for stationary targets or the moving threshold below)
   or 0.5 s of consistent contracting corner ranges to
   reduce positive headroom. Negative acceleration additionally requires
   0.5 s of continuous quality and corroboration. For distance d in metres
   and positive closing speed u in m/s, the legacy target for stationary
   returns and systems without the verified gap library is
   −min(0.5, u² / (2 × (d − 5.5))) m/s². Ramp the preview ceiling at up to
   1 m/s³ with a 0.05 m/s² maximum step. Release signed braking when evidence
   is lost. Faults and ordinary lead handoffs reset the preview. Keep the
   shadow MPC ceiling nonnegative. The signed ceiling only limits the native
   request. It never commands a stop or start. This is no guarantee of
   stopping distance, comfort, or correct detection.

4. PV5 moving lead. After a successful ACC solve, the Rust profile uses the
   current effective tFollow in seconds and StopDistanceCarrot in metres.
   At equal speeds the requested separation is stop distance plus tFollow
   times lead speed. Recompute this arrival target every observation using
   lead speed = ego speed + radar vRel. This is a terminal headway target,
   distinct from the dynamic obstacle cost inside the MPC.

   For moving front tracks, use radar distance projected to the camera EOF.
   The inclusive primary vision thresholds are 0.40 at 80 m, 0.20 at 100 m,
   0.15 at 120 m and 0.10 at 140 m. Interpolate linearly between knots and
   hold 0.10 beyond 140 m within available geometry. These are trial values,
   not calibrated probabilities. Recheck on approach. A score below the
   threshold supplies no visual evidence. The separate corner-only path
   still requires absence of a competing vision hypothesis.

   A radar-selected primary may report zero modelProb. While the published
   score is below 0.40, independently rematch the current camera lead to
   the same measured moving front slot at every solve. Require the range
   threshold for the current image and any nonzero published score. Both
   speed estimates must exceed 1.5 m/s and closing speed must be at least
   2 m/s. A strong forecast alone cannot confirm the match. Retain all
   lane, path, conflict, driver and overlay checks and require at least
   0.5 s on each sensor clock. At a fixed score the rising threshold can
   end support as the target gets closer. The plan carries its own projected
   modelPlusGapVisionDistance (zero for older or strong plans). A new strong
   score cannot revive a stale weak plan. Only one pending sample can bridge a far
   history. The control tick checks the exact model and radar source times,
   track identity, current score, position and speed. Missing evidence
   cancels that permission. No synthetic lead, inflated modelProb, or
   change to shared radar selection, FCW, mode 1 or stationary thresholds.

   A corroborated moving far echo uses the existing preview admission.
   Only a selected, visually supported measured primary front radar lead
   can continue inside 80 m. Check the fast overlay identity, measured state,
   scan freshness, lane, conflicts, errors, maneuvers and driver status.
   A newly acquired primary must approach from outside the target with at
   least 0.5 m/s closing speed for 0.5 s. A continuous far-to-primary handoff
   may reuse the same track history for at most 120 ms, with no output while
   waiting for the fast overlay. Dropping evidence removes authority.
   Mode 4 also counts unfinished observations of the same moving front track
   through the 40% vision transition. Start with a weak visual match and a
   qualified far measurement. Recheck the current primary vision hypothesis
   (at least 40% at the transition), both lane lines, path, conflicts, source
   identity, position and closing speed on each new observation. A forecast
   alone cannot promote a return. The first liveTracks update can reuse the
   pending camera frame without adding camera time. The scan must advance.
   Both clocks must cover 0.5 s before this history can shorten the wait.
   The first fast overlay must follow within 120 ms of the last unselected
   scan, with at most one intervening pending selection. No command is
   issued from this history before the overlay. A new profile starts from
   the current model request, with zero as its minimum seed. On evidence
   loss, the ordinary selected-lead timer retains only its own valid samples.
   Existing full far profiles require a fresh direct point even while pending.

   The native selector rechecks identity before accepting modelPlusGapLimit
   (default -1, inactive). It can only lower the request. It cannot increase
   acceleration, soften stronger braking, engage, start or stop the car.
   Model, speed and navigation limits remain in effect. No changes to
   driver priority, stock collision warnings, CAN, Panda, or other modes.

   For remaining range e and closing speed u, the approach term is
   -u²/(2e - 3u). It blends into e/9 - 2u/3 between e = 4.5u and e = 3u
   (SI units). A small positive allowance below 1 m/s closing permits the
   model to approach a slower lead when still far away. The added bound
   is limited to -0.5 m/s² with at most 1 m/s³ slew and 0.05 m/s² per
   sample. The limit is withdrawn immediately on loss of evidence. The
   slew bound cannot constrain other requests or abrupt disengagement.
   A receding lead cannot initiate additional braking. Only ego speed
   >= 10 m/s and moving leads above 1.5 m/s qualify. A missing or invalid
   AArch64 library disables only the moving-gap profile. The existing far
   preview and separate stationary rule remain. See tools/pv5_radar_preview.

5. PV5 stationary primary lead. On an eligible PV5 with front radar tracks,
   mode 4 can use a successful Carrot ACC lead0 plan before shouldStop or
   FCW. A model holding speed used to ignore this request at highway speed
   after the far preview handed off to a selected stationary lead. This
   path is independent of the optional moving-lead library.

   Require a measured primary front slot, same-lane value 2, state 2,
   substate 3, no misses, fresh fast overlay and visual support for the
   same position and speed. Both confidence values must reach 0.70. Check
   the two lane lines and path without extrapolation. Require absolute
   radar ground speed up to 1.5 m/s, vision speed up to 4 m/s and at
   least three consecutive observations spanning at least 100 ms.
   Acquire and recheck the stationary lead at ego speeds of 5 m/s
   (18 km/h) or above. Below that speed, discard the history and require
   fresh confirmation on re-entry. At exactly 5 m/s both this rule and
   the existing close-queue rule may qualify. Both take the minimum with
   the same ACC target, so the acceleration limits never add together.
   The queue speed target and stop logic are unchanged. The separate
   far and moving-lead features still require 10 m/s.
   Stationary roadside objects can still be misclassified. Poor lane
   coverage, sensor disagreement or a missed frame can prevent braking.

   modelPlusStationaryDistance carries only this solve's qualified range
   in metres. Zero is inactive, including messages from older planners.
   Recheck the current identity, range, visual support, driver state,
   freshness and conflicts at selection. Apply the current negative ACC
   target to the native acceleration and PID upper bound within existing
   limits. Stronger model braking keeps priority. Do not retain the
   request across lost evidence or change stop, restart or FCW handling.

   PC tests used a simulated 110 km/h approach from 160 m with the model
   requesting zero and a supplied ACC target of -3 m/s². After confirmation
   the selected target changed from zero to -3 m/s² with StopReq clear.
   Tests covered 300 combinations of speed, range, radar delay and request.
   An offline replay assumed mode 4 and valid solves on 1,181 usable
   segments out of 1,388. It used recorded ACC targets and reconstructed
   missing front-scan fields from CAN, without revalidating all counters
   or checksums. Of 415 candidate frames, 298 were between 18 km/h
   inclusive and 36 km/h exclusive. No frame passed all checks, including
   coverage and lane confidence. The speed threshold change did not alter
   any of 2,077 compared control ticks. There was no positive highway
   case. False detections, stopping distance, native solver behavior and
   physical braking response have not been established.
