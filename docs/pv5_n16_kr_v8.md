# PV5 N16 KR v8 Jetson release

This optional Jetson model uses the KR v8 ONNX listed by bin9208/jetlink at af6e1411efbd6b182a9a1b9195c1f5bb9f9e9a32. The catalog pins the full graph digest. N16 remains the default. There is no KR v8 eGPU pickle.

## Delivery

On a comma with a saved PV5 identity and the PV5 USB package, select N16 KR v8 in the Carrot Web model library. Restart while parked with the Jetson connected and its SHA-256 USB receiver already enabled. The normal update permission checks apply. Model selection stays fixed for the boot. On another car the KR wrapper is discarded before inference. To revert, select the existing N16 Nav option for the next boot.

The GitHub host archive includes the optional Rust library. The Rust switch is independent of model selection and defaults to off. The driving weights remain at the publisher. For this release the model URL points to the immutable upstream registry. The updated comma client verifies the registry digest and resolves the KR v8 entry before downloading the ONNX. Do not use the registry file itself as the model. A first install requires connectivity for any missing assets. Each cached file in /data/jetson-usb-cache is reused by SHA-256 after verification. An older host cache no longer pins the previous build. The existing driving model digest and file size are unchanged.

## Model inputs and outputs

* Preserve the two production NV12 crops and all five graph-owned state pairs. Map pixels are float32 in the range 0 to 255. The graph divides by 255. The 47 navigation command values remain zero. The existing PV5 N16 navigation switch disables both inputs.
* Align the route segment from 30 m behind to 260 m ahead by rotating its first 10 m toward the vehicle heading. Use the route tangent below 3 m/s. Preserve route pairing, age limits and the existing renderer.
* Keep the full 18,580-value reply for legacy peers and raw prediction capture. The source changes below require a matching rebuilt Jetson host. The previously published host pin is unchanged.
* Validate on a prepared PC with tools/jetlink/check_pv5_models.py, validate_pv5_model_cpu.py and check_pv5_bundle.py. Inputs are synthetic. Equivalent CPU outputs before and after graph patching do not establish road performance, native camera timing, hardware TensorRT engine construction or USB latency.

This release does not redistribute the KR v8 weights or change ATC policy, steering limits or vehicle actuation.

## KR v8 transport candidate

The USB v2 hello carries separate KR v8 capabilities for compact outputs and exact map reuse. Each checks the graph and full serialized spec digests. The local IPC hello also binds each feature to its model. An original N16 descriptor alone authorizes neither KR feature. Reconnect resets negotiation. The Rust switch controls native kernels independently.

* Validate the complete output and recurrent feedback on Jetson before returning the first 2,066 floats. Never manufacture omitted features. The model output payload goes from 74,320 to 8,264 bytes. Disable with `JETLINK_COMPACT_REPLY=0`.
* A new map travels inline with a 24-byte seed header. The host checks its CRC and owns an immutable pixel copy. The sender retains one 256 KiB snapshot and compares every source bit before reusing the cached image. Only identical, unexpired images on the same route and source timestamp with consecutive frames can use a 16-byte reference. Resets, cancellation, gaps and changed pixels cannot reuse an earlier map. Invalid references fail the request. There is no previous-frame map substitution or second map transfer. Disable with `JETLINK_DEFER_NAV=0`.
* Scatter canonical map bytes directly into host input bindings. Keep the original full input fallback for noncanonical float maps. The mapped GPU image conversion requires supported Orin hardware, device recurrence and a successful comparison of both CUDA graphs over four frames including all feedback tensors. A failed comparison restores the original graph. The existing `CARROT_TRT_DIRECT_MAP`, `CARROT_TRT_NATIVE_IMAGE` and `CARROT_TRT_IMAGE_FUSION` overrides each accept 0 to disable that stage.

## PV5 N16 and KR v8 map cadence

The base N16 keeps its own ONNX digest, compact response contract and qualified GPU input path. A new v2 capability, `carrot_n16_exact_map_v1`, supplements its legacy deferred map support. The USB owner selects it at modeld connection only with a live PV5 CarParams, a Jetson peer and the verified base N16 contract. A matching IPC descriptor enables four-frame sampling. A refreshed image is now included directly in the request that consumes it, with no previous-map substitution or follow-up transfer. Shared-memory preview skips the seed header. The 47 base navigation values, including remaining distance, are calculated every frame. Only KR v8 zeroes all commands.

Older Jetson hosts keep the original N16 staging path. Hosts that lack map staging use the existing full inline path. The source change does not repin or publish a Jetson archive. Both endpoints need updated code to activate the new behavior.

The archived bus 0 capture of 0x206 contains 30,460 messages across 102 segments of two drives. The 30,358 positive within-segment intervals give a mean of 5.00016 Hz. This describes CAN arrival rate. Carrot can combine other position sources, and the shared renderer schedules its own work under a CPU budget. JetLink receives a rendered map rather than a raw GPS packet.

On a negotiated exact link, modeld checks the camera frame counter and selects the newest valid map every four frames at 20 Hz. The first valid map enters immediately. Intermediate renders may be skipped. A map arriving between slots may wait up to three more nominal frames. A camera gap or 200 ms elapsed allows selection without waiting for more calls. A late map is used as soon as it arrives after a missed slot. Holding an image never renews its original 500 ms deadline. Invalid guidance, blank maps, disconnection and route mismatch clear the selection. Route changes, model resets and new links bypass the previous selection. Every frame still carries fresh camera and control inputs. The four-frame cadence is independent of the Rust switch. Legacy links keep their prior behavior.

The wire cache still checks the selected image on every frame. Expiry reserves, resets and failed cache checks may require extra full transmissions. Five full images and fifteen references per second describe a steady 20 Hz stream with fresh maps. This does not guarantee an exact USB rate, or identical neural predictions to an unrestricted stream that used additional intermediate maps.

## Offline checks

Use `--model n16` with the original N16 ONNX for the base model. The independent 5 Hz reference includes a right turn and varying remaining distance on this model. Default selection is KR v8. These checks compare scheduled inputs with the intended 5 Hz reference. Legacy deferred maps could lag by a frame, so identical outputs to legacy staging are not expected at every refresh.

With the repository root, third_party/jetlink and tools/jetlink on PYTHONPATH, run `tools/jetlink/validate_kr_transport.py --onnx LOCAL_MODEL` using Python with pytest, ONNX and ONNX Runtime. It checks the model digest, runs the CPU graph twice per synthetic frame and compares model inputs, full outputs, five state pairs and parsed driving values. Twelve frames compare a 5 Hz reference with a scheduled stream containing extra intermediate renders, cancellation and reset. The transport uses loopback.

Run `tools/jetlink/bench_kr_transport.py` for synthetic map processing. Each of three Linux PC trials used 2,000 timed frames per case, one new map every four frames and float32 scalar and map bindings. Median trial results in microseconds follow.

| Native Rust | Inline mean | KR mean | Inline p99 | KR p99 |
|---|---:|---:|---:|---:|
| Enabled | 84.53 | 52.66 | 145.86 | 123.30 |
| Disabled | 251.20 | 74.80 | 406.29 | 175.35 |

These times cover map packing, reconstruction, input validation and binding copies. With one new map every four frames the packed context averages 16,638 bytes versus 65,772 inline, excluding images and USB framing. When the image changes every frame the seed adds 24 bytes each time. Earlier experiments that re-encoded unchanged maps increased CPU cost with Rust enabled. The final implementation skips that conversion. Verify actual TensorRT graph qualification, USB round trips, camera frame gaps and calls above 50 ms separately on hardware. PC results do not establish on-device latency.
