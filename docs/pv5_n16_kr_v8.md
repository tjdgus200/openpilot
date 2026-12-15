# PV5 N16 KR v8 Jetson release

This optional Jetson model uses the KR v8 ONNX listed by bin9208/jetlink at af6e1411efbd6b182a9a1b9195c1f5bb9f9e9a32. The catalog pins the full graph digest. N16 remains the default. There is no KR v8 eGPU pickle.

## Delivery

On a comma with a saved PV5 identity and the PV5 USB package, select N16 KR v8 in the Carrot Web model library. Restart while parked with the Jetson connected and its SHA-256 USB receiver already enabled. The normal update permission checks apply. Model selection stays fixed for the boot. On another car the KR wrapper is discarded before inference. To revert, select the existing N16 Nav option for the next boot.

The GitHub host archive includes the optional Rust library. The Rust switch is independent of model selection and defaults to off. The driving weights remain at the publisher. For this release the model URL points to the immutable upstream registry. The updated comma client verifies the registry digest and resolves the KR v8 entry before downloading the ONNX. Do not use the registry file itself as the model. A first install requires connectivity for any missing assets. Each cached file in /data/jetson-usb-cache is reused by SHA-256 after verification. An older host cache no longer pins the previous build. The existing driving model digest and file size are unchanged.

## Model inputs and outputs

* Preserve the two production NV12 crops and all five graph-owned state pairs. Map pixels are float32 in the range 0 to 255. The graph divides by 255. The 47 navigation command values remain zero. The existing PV5 N16 navigation switch disables both inputs.
* Align the route segment from 30 m behind to 260 m ahead by rotating its first 10 m toward the vehicle heading. Use the route tangent below 3 m/s. Preserve route pairing, age limits and the existing renderer.
* Parse the complete 18,580-value reply. The original N16 compact output path and model-specific precision optimizations remain restricted to their original identity.
* Validate on a prepared PC with tools/jetlink/check_pv5_models.py, validate_pv5_model_cpu.py and check_pv5_bundle.py. Inputs are synthetic. Equivalent CPU outputs before and after graph patching do not establish road performance, native camera timing, hardware TensorRT engine construction or USB latency.

This release does not redistribute the KR v8 weights or change ATC policy, steering limits or vehicle actuation.
