# PV5 Jetlink boot and USB recovery

The boot panel can wait on system and network queries before displaying a frame.
An automatic protocol choice can try v3 before the selected PV5 v2 USB host.
The original matching USB path can wait for Wi-Fi provisioning for up to four
seconds, then rehash both stored installation archives on a read-only CHECK.
These are reproducible opportunities for delay. No device trace identifies
which delay or hardware fault affected a particular boot.

## Boot panel

* Render the CAN standby message first. Use the existing diagnostic panel
  until a valid live carState or the existing authorized parked view is ready.
  The Jetson receives vehicle data from comma. USB service startup alone
  never establishes a fresh vehicle reading.
* Keep the recovery screen on the immutable image. An enrolled PV5 host with
  protected storage can select the installed display through the temporary
  systemd override after starting its USB gate. Existing images first need
  a validated release and the normal bootstrap refresh. Skip early selection
  during pending updates, recovery and incomplete migrations.
* Limit each optional system or network status query to 250 ms while holding
  the panel, and check for a HUD request between queries and every 100 ms
  during idle sleep. Preserve the 1 Hz refresh and vehicle alert priority.
  Report actual USB transfer offsets only on the panel.

## Connection

* Prefer protocol 2 for automatic PV5 USB negotiation with a selected USB
  release. Allow fallback after a failed HELLO. Keep explicit version and
  phone transport choices. For matching v2 PV5 sources, provision Wi-Fi
  concurrently with the standard update and model readiness checks.
* Only the active PV5 USB CHECK can avoid re-reading installation media.
  Require owner policy, matching catalog, source, model contract, bundle
  marker and protected file metadata. Fall back to full digests when timestamps
  or storage are ambiguous. Metadata cannot detect silent media corruption.
  Registration, staging and activation retain the existing content checks.
* Revoke stale permission at disconnect even during the first second of boot.
  After verified cleanup, an eligible matching USB session can retry after
  250 ms once per five seconds. Repeated faults use the normal two-second wait.
  These are retry delays, not measured reconnection times.

## PC verification

Against 45381032ba with the paired Jetson cluster renderer, the same 449 cases
gave 423 passes and 26 failures before the change and 449 passes after it.
They include mocked USB drops with matched and differing pins, slow diagnostic
commands, malformed files, permission expiry, clock rollback and alert priority.
Boot, update, HUD recovery, model and protocol suites also ran on PC.
No physical USB enumeration, CAN reception, startup latency or vehicle behavior
was measured. Local packages require paired release publication and pinning
before existing installations can receive the changes.
