#!/bin/bash
set -euo pipefail
manager=/usr/lib/steamos-nvidia/native-compositor.py
# An ordinary downgrade through Installer Update disables the newer launcher.
if ! /usr/bin/python3 -I "$manager" enabled; then
  exec /usr/lib/steamos/steam-launcher
fi
if ! /usr/bin/python3 -I "$manager" prepare-launch; then
  printf 'Native GPU compositor preparation failed; see its user service log.\n' >&2
  exec /usr/lib/steamos/steam-launcher
fi
export STEAMOS_NVIDIA_GPU_SESSION=1
args=(-steamos3 -steampal -steamdeck -gamepadui -cef-force-gpu -cef-disable-xcomposite-workaround)
if [[ -x "$HOME/devkit-game/devkit-steam" ]]; then
  exec "$HOME/devkit-game/devkit-steam" "${args[@]}"
else
  exec /usr/bin/steam "${args[@]}"
fi
