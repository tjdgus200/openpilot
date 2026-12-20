# PV5 side presence and cut-in evidence

## Side presence

On a real PV5 in Drive, the existing accepted bus 0 0x1BA frame carries
left and right presence candidates at bits 128 and 130. The cyan 옆 물체
label is a silent observation at raw wheel speed 0 to 1.5 m/s. It has no
bearing on lane clearance. Neither an absent label nor a lit label tells
the driver the distance, closing speed or identity of an object.

The signal requires a fresh valid gear, the OEM BSD parser and the same
accepted 24-byte sample as the OEM indicators. Presentation checks
CarState validity and a 150 ms source deadline. The Jetson sender passes
remaining time, subtracts local queuing delay and drops the hint first
under packet pressure. The receiver checks remaining life from arrival.
Transport time between machines is not measured. Old packets omit the hint.
Existing warnings take priority. No new sounds, brightness changes, timers,
subscriptions, model inputs, control requests or lane-change permissions.

## Front radar

Group 2 observations use existing accepted PV5 track data, with 1-based
slots 1 through 32 mapping to track IDs 32 through 63. The candidate list
keeps its existing admission and order. Each entry adds diagnostic fields
for replay. The state names are hypotheses from the local CAN atlas.

| VALID | Byte 6 high nibble | Low nibble | Evidence class |
| --- | --- | --- | --- |
| 2 | 3 | 0 | measured |
| 3 | 4 | 1 through 15 | estimated |
| any other combination | | | unknown |

The upper six bits of byte 16 may point to a second return. A possible
duplicate requires a distinct fresh linked point in the same complete scan,
1 to 16 m closer, with lateral and relative speed differences strictly
below 1.5 m and 1.5 m/s. Two real vehicles can satisfy these tests.
Tracks are never combined or suppressed. Lead selection, SCC, existing
cut-in alerts and actuation do not consume these annotations.

## PC verification limits

A local sample of 36 radar segments, taken every 32nd segment from the
sorted atlas cache, used aligned complete scans and a common timestamp per
scan. The existing nomination filter yielded 46,853 candidate observations
in the same order with and without annotation. Measured, estimated and
unknown counts were 39,274, 7,486 and 93. Twenty observations also met
the link hypothesis. These are repeated observations, not counts of cars
or independently labeled events.

The side-bit cross-check used cached Drive samples and recorded vEgo as a
proxy for raw wheel speed. It checks bit placement only. The PC parser
fixtures separately exercise accepted frames, counter, checksum, timeouts
and expiry. Device latency, physical detections and false-positive rates
remain unverified. Jetson changes here are source only. Existing model
packages and release references are unchanged.
