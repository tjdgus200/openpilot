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

## Cold wake import and allocation follow-up

The manager uses a fresh Python interpreter for processes retired in Park.
The spawn bootstrap also executes the manager script as `__mp_main__`.
Skip supervisor-only imports in that execution. Keep the ordinary manager
imports and process registry in the supervisor. Import the eSIM client at
the hardware accessor. For cold Park workers with Connect disabled and
no reporting client loaded, defer the reporting SDK until an exception.
The launcher still prints the traceback first and tags the fault. No
additional parent process, shared live IPC state or persistent worker is
needed. The one-shot restart remains a direct spawn.

After the existing fresh model check, delay a cold mapsd launch until
readiness and a later valid memory sample at or below 90%. Release feedbackd,
statsd and cweb_push on a subsequent sample. Each extra stage can delay
startup for up to five seconds at the normal supervision cadence, including
when pressure persists. This spreads allocations and does not enforce a RAM
ceiling. Keep running processes and all normal block rules. The camera, DM,
model and controls readiness gates, driver lockout and low-memory events
are unchanged.

Local `pv5_park_memory` events use existing supervision ticks. Observe Park
entry before retirement and after the stop grace, and wake before restart,
at most once above 90% during startup, and again at 25 seconds when ready
or at the 30-second window boundary. Record earlier reversals separately.
The peak comes from fresh device samples only. Record available memory,
the system-wide kernel OOM kill counter and selected managed process IDs,
start ticks and observed exit status where available. Missing values stay
unknown. Limit repeated transitions of each kind to one per 30 seconds.
A three-millisecond budget limits admission of optional procfs reads, not
the latency of a read already in progress. No new subscriptions or uploads.
A change in the global counter cannot identify a victim. A sudden shutdown
can prevent the final sample.

### Linux PC check against 48baef923f

Three trials on each version used the production PythonProcess and launcher
with disposable Params and direct spawn. The probe loaded proclogd, journald,
selfdrived, feedbackd, radard, navd, locationd and carrot_navi in separate
workers and waited without running their service loops. All eight direct
children were reaped on every trial. Median proportional set size in MiB:

| Measured set | Baseline | Candidate |
| --- | ---: | ---: |
| Eight workers | 380.36 | 296.37 |
| Workers with parent harness and resource tracker | 447.84 | 355.33 |

The candidate suite passed 1,610 tests and 160 subtests. Both versions had
the same three failures (process catalogue mismatch for obdd and Park View,
the existing CPU affinity expectation and an isolated tile test missing
Path) and one AGNOS-only skip. The probe does not establish target peak
RAM, physical braking or steering behavior, or prevention of a device reset.
