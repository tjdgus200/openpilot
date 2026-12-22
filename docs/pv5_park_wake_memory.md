# PV5 Park wake memory

The manager can request a full camera after a short Park interval. The old
camera process can exit before its encoder, model or viewer clients. Those
clients can still own imported buffers. In that interval the previous
supervisor admitted another camera even though the model restart was held.

During a cold Park return, wait for retiring camera clients to exit before
allocating a new camera and starting the staged inference sequence. Keep a
running full-profile camera. Reuse normal nonblocking exit checks and the
existing stop and reap policy. No wait loop or new process was added. A slow
client can delay camera readiness until it exits. Ordinary driving startup
does not use this gate. Park admission, freshness, memory warnings, the
driver-monitoring lockout, camera selection and control limits are unchanged.

Fresh Python workers also imported NumPy solely to check a scalar type in
the shared JSON logger. Look up that type when NumPy is already loaded.
Python values, NumPy booleans and the fallback representation retain their
wire behavior regardless of module import order.

## PC verification

Against a061209879, tests reproduced overlapping cold starts for eight
outgoing owner cases, a manager decision on an encoder, and an unnecessary
logging dependency. All ten reproductions pass with the change. The extended
Linux suite passed 326 tests plus 46 subtests, with no skips. It includes
real PC VisionIPC JPEG, padded stride, repeated camera switching, Park CAN
witness, process retirement and crash reporting. The process-log collection
test raised a Python warning about forking a multithreaded test process.

Three independent fresh interpreters imported the manager as a spawn child,
the launcher, and respectively proclogd, journald and feedbackd. All three
remained alive while reading smaps_rollup. Median of three trials in MiB:

| Sum for three workers | Reference | Candidate |
| --- | ---: | ---: |
| Proportional set size | 139.42 | 116.49 |
| Private clean and dirty | 121.14 | 103.18 |

The test measures startup imports only. The PC camera backend uses shared
memory. These results cannot establish target RAM savings, the cause of a
particular Park exit, an out-of-memory kill or road readiness. Confirm on
hardware with time-aligned Park flags, camera and UI process lifetimes,
memory pressure and kernel exit evidence before attributing a restart.
