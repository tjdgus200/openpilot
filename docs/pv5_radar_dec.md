# PV5 longitudinal control modes

This project uses software from Haibin Wen and SUNNYPILOT LLC and is licensed under a custom license requiring permission for use.

This software is licensed under a custom license requiring permission for use.

[License and notices](pv5_radar_dec_license.md) · [sunnypilot radar policy](https://github.com/sunnypilot/sunnypilot/blob/802cfde316258e978fd5de3c954e7b82574a2bf2/sunnypilot/selfdrive/controls/lib/dec/dec.py) · [constants](https://github.com/sunnypilot/sunnypilot/blob/802cfde316258e978fd5de3c954e7b82574a2bf2/sunnypilot/selfdrive/controls/lib/dec/constants.py)

## Operating scope

PV5 → 주행 보조 → 종방향 제어 방식. The master Pv5LongitudinalAssist and the two child choices are persistent booleans, default off. They are read once at planner startup. Turning the master off preserves the child values. A previously saved DEC selection alone no longer activates DEC. No settings are changed automatically.

| Master | Radar DEC | Model with radar assist | Next planner start |
| --- | --- | --- | --- |
| Off | Either | Either | Original Carrot settings |
| On | Off | Off | Original Carrot settings |
| On | On | Off | Radar DEC only while Experimental Mode is active |
| On | Either | On | Model with radar assist, independent of Experimental Mode |

All assist modes require a real, non-passive Hyundai-brand KIA_PV5, openpilot longitudinal control, radar available and EnableRadarTracks 1, 2 or 3. Other configurations retain their original ACC and experimental paths. SCC deceleration assistance and cut-in acceleration hold have separate purposes and retain their own settings.

## Model with radar assist

Pv5ModelRadarAssist uses the lower of the model acceleration and the existing ACC target during active moving PID control in Drive. The model contribution is bounded by the existing reset and acceleration limits. A stronger MPC deceleration is never raised by this selector. An incoming model stop flag does not request a stop in this mode. MPC velocity, jerk, stop decisions and subsequent signal guards remain in place. The target is feedforward into the existing controller, so the controller output may differ from the requested acceleration. Selecting a lower model target marks the plan source e2e, which also excludes cruise coasting relief.

Stale or malformed inputs, invalid radar state, pedals, inactive control, stationary or soft hold, forced deceleration and failed solves bypass the additional model contribution. The controller does not combine DEC and the model cap or reconfigure the radar. Experimental Mode still affects the planner trigger schedule. No new inference, subscriptions, polling or CAN commands are added.

## Radar DEC

This is a local experimental adaptation of the radar branch. It neither replaces radar decoding and lead selection nor reinstates the retired PV5 entry prediction. No added inference, subscriber, vehicle command path or background task.

### Radar policy

- The policy updates once per fresh model frame. It filters primary lead presence, the final point of the 33-point model trajectory relative to expected range, stopping evidence and prior MPC crash evidence. It preserves the upstream confidence, dwell and override logic. Filtered crash evidence takes precedence. A moving vehicle with an existing filtered lead normally requests ACC even if the model asks for deceleration. The lead need not be the merging vehicle. This is not a general veto on positive acceleration.
- On the eligible experimental path, Carrot starts in ACC and keeps its obstacle MPC. Carrot's own mode changes take precedence. In the DEC blended state a successful ACC solution may be limited by the model's desired acceleration subject to the lower acceleration bound. The stronger MPC deceleration is preserved. Either stop request counts. The velocity reference remains MPC-based to avoid a second model speed correction through the PV5 PID. The source is e2e only when the model lowers the acceleration at this selector. Existing coasting and signal logic still run afterward.
- Inactive control, driver pedals, non-Drive, CAN/radar faults, invalid or stale input, and failed MPC solves clear decision history. The DEC input age bound is 200 ms. A solver reset also clears last_solve_ok because the older solution_status is reset to zero on failure. These checks remove the DEC contribution only. Original controller limits and fault handling remain in place.

### Original DEC comparison, 2026-12-17

Compared with the local tree after removal of the entry preview. 60,000 seeded valid inputs matched the upstream radar mode, duration, timeout and urgency (1,380 mode changes). This checks the decision policy only. The adapter, MPC, PID and downstream Carrot logic differ from sunnypilot.

PC replay used fixed observations and the native optimizer. With the recorded trigger schedule, DEC off and DEC selected with Experimental Mode off matched the prior planner and controller outputs on the compared samples (5,985 plans, 18,369 active control samples). For the enabled comparison both ACC and DEC used the same model timestamps and latest preceding radar state, without the fast radar overlay. Experimental Mode can change the actual trigger cadence. Unmatched records were excluded, including warm-up. The two schedules cannot be compared sample for sample.

| Window group | Active decisions in ACC | Active decisions in blend | Changed targets | Changed active controller samples |
| --- | ---: | ---: | ---: | ---: |
| 47 previously selected cut-in, adjacent and curve windows | 2590 | 40 | 0 | 0 of 13158 |
| 15 additional disagreement windows | 1024 | 20 | 16 | 80 of 5210 |

The second group was selected from the same logs for negative model requests with positive planner and controller values. Only one additional window changed. At maximum command difference the ACC request of +0.110 became −0.308 m/s². In the taxi case all 43 active decisions remained ACC. Just before driver braking the model requested −0.797, both planners requested +0.350 and both controller outputs were +0.441 m/s². Values are replayed controller commands before optional additional guards. They do not measure vehicle acceleration, stopping distance or collision avoidance. No road validation or device installation was performed.

## Parent and mode verification, 2026-12-17

Replayed 47 selected windows and 15 additional disagreement windows from the same recordings, with fixed observations. 44 windows contain active controller samples. Compared seven configurations at both recorded plan timing and model timing. The disabled master with both children selected and the enabled master without children matched unmodified Carrot. DEC alone with the master enabled matched the preceding DEC implementation. Both children selected matched model assist alone.

| Schedule | Matched plans | Active control samples | Taxi command before pedal, baseline to model assist (m/s²) | Adjacent windows with positive to negative changes |
| --- | ---: | ---: | --- | ---: |
| Recorded, Experimental Mode off | 5985 | 18369 | +0.457 to −0.697 | 1 of 11 |
| Model, Experimental Mode on with DEC as reference | 5985 | 18368 | +0.441 to −0.706 | 2 of 11 |

Compared pre-optional-guard controller commands, excluding unmatched inputs and inactive samples. In the seven curve windows the active commands were unchanged on each schedule. No stop or FCW difference occurred on matched active plans. This sample cannot rule out unwanted deceleration elsewhere.

At recorded timing, one adjacent-vehicle window had 19 positive-to-negative control samples spanning 0.175 s. At the most negative of these samples the cruise MPC target was −0.090 and the model target −0.167 m/s². The controller command changed from +0.022 to −0.055 m/s². The tracked lead stayed the same. Clamping only negative model acceleration to zero at the selector removed all 19 reversals. This identifies the input responsible, not the visual cue that caused the model output. The taxi case also lost all 58 reversals in that counterfactual. These are PC comparisons with driver and vehicle observations held fixed. They do not establish physical braking performance, road safety or whether a given deceleration was warranted.
