#!/bin/bash
# Build the pinned community GPU compositor in a prepared SteamOS build root.
set -euo pipefail
root=$(realpath "${1:?Usage: build-native-compositor.sh STEAMOS_BUILD_ROOT OUTPUT_DIRECTORY}")
out=$(realpath -m "${2:?Output directory is required}")
repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
# shellcheck source=build-root-guard.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/build-root-guard.sh"
[[ ! -e $out ]] || { printf 'Output directory already exists: %s\n' "$out" >&2; exit 1; }
require_stable_build_root "$root"
chroot "$root" pacman -S --noconfirm gcc glibc linux-api-headers libglvnd libx11 libxcb libxdamage libxfixes libxext xorgproto vulkan-headers vulkan-icd-loader
work=$(chroot "$root" mktemp -d /tmp/native-compositor-build.XXXXXX)
cp -a "$repo/third_party/steam-nvtfp/." "$root$work/"
python3 -I - "$root$work" <<'VERIFY'
import hashlib,json,sys
from pathlib import Path
root=Path(sys.argv[1])
source=json.loads((root/'source.json').read_text())
assert source['commit']=='7d6e438a994cd4da7b22187ff50582f0e5303367'
for name,expected in source['files'].items():
    assert Path(name).name==name
    assert hashlib.sha256((root/'src'/name).read_bytes()).hexdigest()==expected,name
VERIFY
chroot "$root" gcc -O2 -Wall -Wextra -fno-lto -fvisibility=hidden -shared -fPIC \
  "$work/src/shim-hooks.c" "$work/src/shim-gpu.c" "$work/src/shim-cpu.c" \
  "$work/src/shim-libs.c" "$work/src/shim-x11.c" -ldl -lpthread -o "$work/steamwebhelper-nv-tfp-vk.so"
chroot "$root" gcc -O2 -Wall -Wextra "$work/src/nvtfp-helper.c" -lEGL -lGL -lvulkan -o "$work/nvtfp-helper"
mkdir -p "$out"
install -m 755 "$root$work/steamwebhelper-nv-tfp-vk.so" "$root$work/nvtfp-helper" "$out/"
install -m 644 "$root$work/LICENSE" "$out/steam-nvtfp-LICENSE"
python3 -I - "$out" "$root$work/source.json" <<'PROVENANCE'
import hashlib,json,sys
from pathlib import Path
out=Path(sys.argv[1]);source=json.loads(Path(sys.argv[2]).read_text())
source['source_files']=source.pop('files')
source['files']={name:hashlib.sha256((out/name).read_bytes()).hexdigest() for name in ('steamwebhelper-nv-tfp-vk.so','nvtfp-helper')}
(out/'native-compositor-build.json').write_text(json.dumps(source,indent=2)+'\n')
PROVENANCE
printf 'Native GPU compositor artifact: %s\n' "$out"
