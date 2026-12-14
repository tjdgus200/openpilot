# PV5 N16 KR v8 offline port

This optional Jetson model uses the KR v8 ONNX listed by bin9208/jetlink at af6e1411efbd6b182a9a1b9195c1f5bb9f9e9a32. The catalog pins the full graph digest. N16 remains the default. There is no KR v8 eGPU pickle.

## Local delivery

The private PC build produces a hash-named pair in jetson-usb-cache. Both files must be provisioned in the existing /data/jetson-usb-cache on the comma before selecting the model. The offline.invalid URLs are non-downloadable sentinels for the existing format-2 USB schema. No network fallback is attempted for this pair. The library checks the last PV5 identity and file sizes. Normal USB delivery checks SHA-256 and existing receiver policy before use. Replacing files of equal size does not bypass digest verification. Activation follows the existing next-boot selection. On another car the KR wrapper is discarded before inference. To revert, select the existing N16 Nav option for the next boot.

## Model inputs and outputs

* Preserve the two production NV12 crops and all five graph-owned state pairs. Map pixels are float32 in the range 0 to 255. The graph divides by 255. The 47 navigation command values remain zero. The existing PV5 N16 navigation switch disables both inputs.
* Align the route segment from 30 m behind to 260 m ahead by rotating its first 10 m toward the vehicle heading. Use the route tangent below 3 m/s. Preserve route pairing, age limits and the existing renderer.
* Parse the complete 18,580-value reply. The original N16 compact output path and model-specific precision optimizations remain restricted to their original identity.
* Validate on a prepared PC with tools/jetlink/check_pv5_models.py, validate_pv5_model_cpu.py and check_pv5_bundle.py. Inputs are synthetic. Equivalent CPU outputs before and after graph patching do not establish road performance, native camera timing, hardware TensorRT engine construction or USB latency.

No public model redistribution, automatic installation, change to ATC policy, steering limits or vehicle actuation is part of this port.
