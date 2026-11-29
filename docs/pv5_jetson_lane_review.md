# PV5 Jetson lane-marking replay and shadow mode

The shadow decision is recorded in `modelV2.meta.pv5LaneReview` with its side in
`pv5LaneReviewSide`. With the vision lane-change switch off, steering admission uses the existing OEM policy.
Previously installed Jetson packages do not advertise this capability.

A fresh OEM camera code 8 immediately before a physical turn signal can arm a
one-second comparison with the OEM report. This comparison starts when the same side switches to a
fresh hidden/unknown display state (0 or 1). A fresh same-side OEM BSD report,
the existing side-object checks and valid radar data are required. A conflicting
marking, changed signal, invalid data or timeout cancels the observation.

The Jetson reuses all six planes of camera 0 in the existing 512×256 road warp.
After sending the main inference reply, it can copy one road frame (192 KiB)
into an idle worker, at most four times per second. The worker reconstructs
color locally for UNetMultiLane and checks the selected boundary against the
same frame's driving-model geometry. No additional image is sent over USB.
An unobservable or ambiguous marking produces an unknown result.

New paired peers negotiate a 19-byte result containing source frame, requested
sides, both marking IDs, both confidences and GPU inference milliseconds. A single
forward pass serves a bilateral request. CUDA events measure the observer's GPU
execution between input upload and output readback. Comma matches each reply to
the requested frame and expires observations 250 ms after the camera SOF.
Peers using the previous ten-byte response carry frame, side, type and confidence. Values
0 and 1 in the signed type byte retain their legacy dashed and solid meanings.
Values 2 through 11 encode the author's class ID plus one. Older Commas ignore
these new types. On current Commas, `modelV2.meta.pv5LaneReviewClass` records
the fresh class (0 means unknown or legacy). Only class 2, single white dashed,
can corroborate a dashed observation. Yellow dashed and mixed markings cannot.
This shadow verdict is diagnostic. The opt-in lane-change policy below evaluates the bilateral color observations separately.

Model inputs and class IDs follow the
[author's deployment](https://github.com/cqu20160901/UNetMultiLane_onnx_tensorRT_rknn_horizon).
There is no independent orange class. A class prediction is evidence about the
paint seen by the camera and does not describe an instrument-cluster icon.

The FP32 segmentation output is 9×480×640 (10.55 MiB per sample). Its transfer
from the GPU and the RGB preprocessing use local Jetson resources. The sampler
skips busy or late frames; concurrent timing on the target Orin is unmeasured.

On the first installation of a paired color-observer USB package, comma obtains the author's
[pinned ONNX](https://github.com/cqu20160901/UNetMultiLane_onnx_tensorRT_rknn_horizon/blob/829784d69e9acf4fbbe2d3d9cbd31bc2d3b344df/onnx/UnetLane_mutilLane_ZQ.onnx)
and checks its size and SHA-256. The normal parked USB update registers it as
model data on Jetson before probing the driving package. Jetson can build the
observer with its own Wi-Fi off. Later updates reuse the registered source.
If the optional source is unavailable, the driving package can still activate.
A private bundle can also supply the verified source with `--private-lane-model FILE`.

## CarrotWeb

Under **Settings → PV5 → Driving Assist**, **Jetson Lane Marking Observation
(Experimental)** requests the indicated side while a single turn signal is on.
The independent **Jetson 차선 색 상시 테스트** switch requests both sides even
with the signals off. Both observation switches default to off. They can display fresh GPU timing and
paint classifications on comma. The stock PV5 cluster receives the original
camera's lane information, including while the continuous test is enabled.

The separate **Jetson 차선 인식 기반 차선 변경 (실험)** switch defaults to off.
Enabling it requests both ego boundaries continuously from a color-capable
Jetson. Both sides share one inference on the existing road image. Camera
calibration, frame freshness and the worker's existing load budget still apply.
When the switched-on observer is unavailable, that lane change must wait.

The vision policy uses the marking on the requested side and the existing
Carrot lane-check selection. In color-only mode eligible markings include
single white dashed and single white solid. Paint color cannot establish
permission to cross a marking. A fresh clear BSD report, radar and a
sufficiently wide, observed adjacent lane are required independently. Yellow,
mixed, unclassified and expired results do not authorize a start. Turning the
switch off restores the OEM-based admission policy. Neither observation-only
switch enables this policy.

On the Jetson HUD, `LANE` in the timing strip shows the lane observer's most
recent GPU inference time in milliseconds. The HUD reads the local timing
summary once per second. Samples expire after two seconds and show `-- ms`
until a new measurement arrives. This display lifetime applies only to timing.

During a supported Jetson package update, the candidate probe prepares and
checks a local TensorRT plan while the inference service is stopped. A Jetson
without a validated plan does not advertise lane review. Turning on the web
switch permits observation when the paired Jetson advertises the capability
and the vehicle conditions above are met. Results are also recorded in the
driving log. Normal operation requires no terminal command or service environment edit.

## Earlier grayscale classifier replay

The following numbers describe the previous Xiaoge model. The replay paired
archived narrow-camera video with the recorded model
boundaries and calibration for the same camera frame. The 512×256 luma input
was reconstructed from compressed video. The tested samples included 69
distinct frames from 17 segments, with 73 evaluations across overlapping sets.

| Selected samples | Original full-camera pipeline | Proposed road-warp pipeline |
| --- | ---: | ---: |
| Correct dashed | 10/10 | 4/10 |
| Correct solid | 4/4 | 2/4 |
| Reported dashed without a clear dashed boundary | 10/25 | 0/25 |

The remaining eight primary cases were unknown. In one solid-to-dashed
transition the recorded boundary probabilities stayed below 0.5 on all three
later labelled dashed frames, so the auxiliary network was skipped. OpenCV and
ONNX Runtime on PC agreed on all 73 decisions. These observations do not
establish on-device latency, GPU memory cost or a reliable visual fallback for
automatic lane changes.
