#!/usr/bin/env bash

export OMP_NUM_THREADS=1
export MKL_NUM_THREADS=1
export NUMEXPR_NUM_THREADS=1
export OPENBLAS_NUM_THREADS=1
export VECLIB_MAXIMUM_THREADS=1

# models get lower priority than ui
# - ui is ~5ms
# - modeld is 20ms
# - DM is 10ms
# in order to run ui at 60fps (16.67ms), we need to allow
# it to preempt the model workloads. we have enough
# headroom for this until ui is moved to the CPU.
export QCOM_PRIORITY=12

# C3XL app-only v1
# An older updater may source this file before starting the new checkout.
# Report the installed OS even if tmux inherited a different target version.
AGNOS_VERSION=""
if [ -r /VERSION ]; then
  AGNOS_VERSION="$(< /VERSION)"
fi
export AGNOS_VERSION

export STAGING_ROOT="/data/safe_staging"
