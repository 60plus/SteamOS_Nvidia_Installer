#!/bin/bash
set -euo pipefail
cd "$HOME/.local/share/Steam/steamrt64"
if [[ "${STEAMOS_NVIDIA_GPU_SESSION-}" != 1 ]]; then
  exec ./steamwebhelper "$@"
fi
for arg in "$@"; do
  if [[ "$arg" == --type=* ]]; then exec ./steamwebhelper "$@"; fi
done
base=/usr/lib/steamos-nvidia/native-compositor
export NVTFP_SAVED_PRELOAD="${LD_PRELOAD-}"
export NVTFP_NO_CPU=1 NVTFP_STATS=1
export NVTFP_HEALTH_DIR="$HOME/.local/state/steamos-nvidia/native-compositor/health"
export NVTFP_HELPER="$base/nvtfp-helper"
export LD_PRELOAD="$base/steamwebhelper-nv-tfp-vk.so${LD_PRELOAD:+:$LD_PRELOAD}"
exec ./steamwebhelper "$@"
