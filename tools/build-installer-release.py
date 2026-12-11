#!/usr/bin/env python3
"""Build a signed installer integration release; never uploads or publishes it."""
import argparse
import base64
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import tarfile

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('installer_update', ROOT / 'scripts/installer-update.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


def bundled_support(native_compositor_dir):
    # Keep the archive contract accepted by public 0.1.0/0.1.1 updaters.
    # Their existing apply step sources this signed script before installing units.
    function = '''
# Generated from the compositor source and verified artifacts by the release builder.
pc_install_bundled_native_compositor() {
  local root="$1" target staged
  mkdir -p "$root/usr/lib/steamos-nvidia" || return 1
'''
    if native_compositor_dir is None:
        raise ValueError('A native compositor artifact is required')
    native_compositor_dir = Path(native_compositor_dir)
    metadata = json.loads((native_compositor_dir / 'native-compositor-build.json').read_text())
    if metadata['commit'] != 'ec0bc2c6665f3b34d5ffe8150102463219050130':
        raise ValueError('Unreviewed native compositor source')
    if set(metadata['files']) != {'steamwebhelper-nv-tfp-vk.so', 'nvtfp-helper'}:
        raise ValueError('Incomplete native compositor artifact')
    for name, expected in metadata['files'].items():
        if hashlib.sha256((native_compositor_dir / name).read_bytes()).hexdigest() != expected:
            raise ValueError('Native compositor checksum mismatch: ' + name)
    entries = [(name, ROOT / 'scripts' / name, 0o755 if name.endswith('.sh') else 0o644)
               for name in ('native-compositor.py', 'legacy-ui-migration.py', 'gpu-helper.sh', 'gpu-launcher.sh')]
    entries += [('native-compositor/' + name, native_compositor_dir / name, mode)
                for name, mode in (('steamwebhelper-nv-tfp-vk.so', 0o755), ('nvtfp-helper', 0o755),
                                   ('native-compositor-build.json', 0o644), ('steam-nvtfp-LICENSE', 0o644))]
    for name, path, mode in entries:
        helper = path.read_bytes()
        encoded = base64.b64encode(helper).decode()
        sha = hashlib.sha256(helper).hexdigest()
        function += f'''
  target="$root/usr/lib/steamos-nvidia/{name}"
  mkdir -p "$(dirname "$target")" || return 1
  staged="$(mktemp "$target.XXXXXX")" || return 1
  if ! printf '%s' '{encoded}' | base64 -d > "$staged"; then
    rm -f "$staged"; return 1
  fi
  if [[ $(sha256sum "$staged" | cut -d ' ' -f1) != {sha} ]]; then
    rm -f "$staged"; return 1
  fi
  chmod {mode:o} "$staged" && mv "$staged" "$target" || {{ rm -f "$staged"; return 1; }}
'''
    function += '}\n'
    return (ROOT / 'lib/pc-support.sh').read_bytes() + function.encode()


def build(output, version, steamos, notes, key, mangoapp_dir=None, gamescope_dir=None, native_compositor_dir=None):
    if not m.VERSION_RE.fullmatch(version):
        raise ValueError('Invalid release version')
    output.mkdir(parents=True, exist_ok=False)
    installer = (ROOT / 'steamos-nvidia-installer.sh').read_text()
    contents = {}
    sources = {'overlay': mangoapp_dir, 'gamescope': gamescope_dir}
    for name in m.FILES:
        group = next((g for g, names in m.OPTIONAL_GROUPS.items() if name in names), None)
        if group is not None:
            # A group is included only when its directory is given, and then in full,
            # which is what the manifest validator requires of it.
            if sources[group] is not None:
                contents[name] = (sources[group] / name).read_bytes()
            continue
        if name == 'pc-support.sh':
            contents[name] = bundled_support(native_compositor_dir)
        elif name == 'repatch.sh':
            contents[name] = (installer.split("<<'REPATCH'\n", 1)[1].split('\nREPATCH\n', 1)[0] + '\n').encode()
        elif name == 'steamos-update':
            contents[name] = (installer.split("<<'WRAP'\n", 1)[1].split('\nWRAP\n', 1)[0] + '\n').encode()
        else:
            folder = 'lib' if name == 'pc-support.sh' else 'images' if name.endswith('.png') else 'scripts'
            contents[name] = (ROOT / folder / name).read_bytes()
    bundle = output / 'installer-bundle.tar'
    with tarfile.open(bundle, 'w', format=tarfile.USTAR_FORMAT) as archive:
        for name, data in sorted(contents.items()):
            member = tarfile.TarInfo(name)
            member.size = len(data); member.mode = m.FILES[name][1]
            archive.addfile(member, io.BytesIO(data))
    manifest = {'format': 1, 'version': version, 'steamos': steamos,
                'notes': notes, 'bundle_sha256': m.digest(bundle.read_bytes()),
                'files': {name: m.digest(data) for name, data in contents.items()}}
    m.validate_manifest(manifest)
    path = output / 'installer-manifest.json'
    path.write_text(json.dumps(manifest, sort_keys=True, indent=2) + '\n')
    subprocess.run(['openssl', 'pkeyutl', '-sign', '-inkey', str(key), '-rawin',
                    '-in', str(path), '-out', str(output / 'installer-manifest.sig')], check=True)
    print('Release assets prepared:', output)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--version', default=(ROOT / 'VERSION').read_text().strip())
    parser.add_argument('--steamos', action='append', required=True)
    parser.add_argument('--notes', type=Path, required=True)
    parser.add_argument('--mangoapp-dir', type=Path, help='Include a built overlay artifact and its provenance/license')
    parser.add_argument('--gamescope-dir', type=Path, help='Include a built Gamescope artifact and its provenance/license')
    parser.add_argument('--native-compositor-dir', type=Path, required=True, help='Built native GPU compositor artifact')
    parser.add_argument('--signing-key', type=Path, required=True)
    args = parser.parse_args()
    build(args.output, args.version, args.steamos, args.notes.read_text(), args.signing_key,
          args.mangoapp_dir, args.gamescope_dir, args.native_compositor_dir)
