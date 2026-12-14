#!/bin/bash
# A legacy host-path wrapper can still call this file directly before migration.
if [[ ${BASH_SOURCE[0]-} == "$0" && ${0##*/} == gpu-helper.sh ]]; then
  cd "$HOME/.local/share/Steam/steamrt64" || exit 1
  exec ./steamwebhelper "$@"
fi

# Sourced by non-interactive Bash in this Game Mode session. Do not change
# the invoking shell's options, positional arguments, cwd or existing preload.
[[ ${STEAMOS_NVIDIA_GPU_SESSION-} == 1 && -n ${HOME-} &&
   ${BASH_ENV-} == "$HOME/.local/share/steamos-nvidia/gpu/webhelper-env.bash" ]] || return 0
if [[ ${SteamAppId:-0} != 0 || ${SteamGameId:-0} != 0 || ${STEAM_COMPAT_APP_ID:-0} != 0 ]]; then
  unset BASH_ENV STEAMOS_NVIDIA_GPU_SESSION STEAMOS_NVIDIA_GPU_LAUNCH
  return 0
fi
[[ $- != *[ics]* && ! -v BASH_EXECUTION_STRING ]] || return 0
[[ ${0##*/} == steamwebhelper.sh || ${0##*/} == bash ]] || return 0

_steamos_nvidia_start_browser() {
  local arg launch contents expected base state steam script="$0" interpreter
  local -a params
  base="$HOME/.local/share/steamos-nvidia/gpu"
  state="$HOME/.local/state/steamos-nvidia/native-compositor"
  steam="$HOME/.local/share/Steam/steamrt64"
  # Steam Runtime's Bash sources this file while $0 still names Bash.
  # Read only our own invocation. Never evaluate the arguments as shell code.
  if [[ ${script##*/} == bash ]]; then
    [[ -r /proc/self/cmdline ]] || return 0
    {
      IFS= read -r -d '' interpreter || return 0
      IFS= read -r -d '' script || return 0
      [[ ${interpreter##*/} == bash && ${script##*/} == steamwebhelper.sh &&
         -f $script && ! -L $script && -O $script && $script -ef "$steam/steamwebhelper.sh" ]] || return 0
      mapfile -d '' -t params || return 0
    } < /proc/self/cmdline
    set -- "${params[@]}"
  fi
  [[ -f $script && ! -L $script && -O $script && $script -ef "$steam/steamwebhelper.sh" ]] || return 0
  unset BASH_ENV
  for arg in "$@"; do
    [[ $arg != --type=* ]] || return 0
  done
  [[ -f "$state/active-launch" && ! -L "$state/active-launch" && -O "$state/active-launch" &&
     -r "$base/steamwebhelper-nv-tfp-vk.so" && -x "$base/nvtfp-helper" &&
     -x "$steam/steamwebhelper" && ! -L "$steam/steamwebhelper" &&
     ! -L "$steam/steamwebhelper.sh" && $base != *[[:space:]:]* ]] || return 0
  IFS= read -r launch < "$state/active-launch" || return 0
  [[ ${#launch} == 32 && $launch == "${STEAMOS_NVIDIA_GPU_LAUNCH-}" ]] || return 0
  # Steam may replace the script after preparation. Only reproduce this exact
  # launch sequence. Any new script runs normally and gets no GPU workaround.
  expected='#!/bin/bash

set -eu

DIR="$(dirname "$0")"
cd "${DIR}"

exec ./steamwebhelper "$@"
'
  if IFS= read -r -d '' -n 85 contents < "$script"; then return 0; fi
  [[ $contents == "$expected" ]] || return 0
  cd "$steam" || return 0
  export NVTFP_SAVED_PRELOAD="${LD_PRELOAD-}"
  export NVTFP_NO_CPU=1 NVTFP_STATS=1
  export NVTFP_HEALTH_DIR="$state/health"
  export NVTFP_HELPER="$base/nvtfp-helper"
  export LD_PRELOAD="$base/steamwebhelper-nv-tfp-vk.so${LD_PRELOAD:+:$LD_PRELOAD}"
  exec ./steamwebhelper "$@"
}
_steamos_nvidia_start_browser "$@"
unset -f _steamos_nvidia_start_browser
