#!/usr/bin/env python3
"""Return from the 0.3.2 startup failure without reinstalling SteamOS.

Installed system (SSH/TTY): sudo python3 recover-steam-032.py --apply
Recovery USB: sudo python3 recover-steam-032.py --disk /dev/DEVICE --apply
Omit --apply to inspect only. This never formats a disk or reinstalls SteamOS.
"""
import argparse
import contextlib
import hashlib
import json
import os
from pathlib import Path
import pwd
import shutil
import stat
import subprocess
import sys
import tempfile
import time

VENDOR = b'#!/bin/bash\n\nset -eu\n\nDIR="$(dirname "$0")"\ncd "${DIR}"\n\nexec ./steamwebhelper "$@"\n'
STUB = b'#!/bin/bash\nexec /usr/lib/steamos-nvidia/gpu-helper.sh "$@"\n'
BROKEN = STUB + b'#' + b' ' * (len(VENDOR) - len(STUB) - 2) + b'\n'
VERSION_SHA = 'f6fb4f236afef908091fe85f9b1961ef18b3ffb373e15d3e8880239bb6bd2a1e'

def run(*args):
    return subprocess.check_output([str(a) for a in args], text=True).strip()

def read_state(home):
    path = home / '.steamos-nvidia-driver/last.json'
    value = json.loads(path.read_text())
    if value.get('status') not in ('ready', 'rollback-selected'):
        raise ValueError('No completed update is available to return from.')
    if {value.get('source'), value.get('target')} != {'A', 'B'}:
        raise ValueError('Unexpected previous-slot identifiers.')
    if value.get('integration') != {'version': '0.3.2', 'manifest_sha256': VERSION_SHA}:
        raise ValueError('The last completed transaction is not this 0.3.2 release.')
    return value

def check_wrapper(home):
    path = home / 'deck/.local/share/Steam/steamrt64/steamwebhelper.sh'
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or path.read_bytes() not in (VENDOR, BROKEN):
        raise ValueError('Steam wrapper is different from the known 0.3.2 or original file. Nothing overwritten.')
    for parent in path.parents:
        if parent == home:
            break
        if parent.is_symlink():
            raise ValueError('Unexpected symlink in Steam wrapper path.')
    return path

def restore_wrapper(path, backup):
    info = path.lstat()
    data = path.read_bytes()
    if data not in (VENDOR, BROKEN):
        raise ValueError('Steam wrapper changed during recovery.')
    backup.mkdir(parents=True, mode=0o700, exist_ok=False)
    (backup / 'steamwebhelper.sh').write_bytes(data)
    if data == VENDOR:
        return
    fd, temp = tempfile.mkstemp(prefix='.recovery032-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(VENDOR)
            stream.flush()
            os.fsync(stream.fileno())
            os.fchmod(stream.fileno(), stat.S_IMODE(info.st_mode))
            os.fchown(stream.fileno(), info.st_uid, info.st_gid)
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)
    if path.read_bytes() != VENDOR:
        raise ValueError('Steam wrapper verification failed.')

def online(apply, home=Path('/home'), base=Path('/usr/lib/steamos-nvidia')):
    state = read_state(home)
    current = json.loads((base / 'integration-version.json').read_text())
    if current != state['integration']:
        raise ValueError('This is not the affected running 0.3.2 system.')
    wrapper = check_wrapper(home)
    print('Affected release: 0.3.2. Previous system: slot ' + state['source'])
    if not apply:
        print('CHECK ONLY. No services, files or boot selection changed.')
        return
    if state['status'] == 'ready':
        subprocess.run(['/usr/bin/python3', '-I', '/usr/lib/steamos-nvidia/driver-change.py', 'rollback'], check=True)
    if run('steamos-bootconf', 'selected-image') != state['source']:
        raise ValueError('Previous system was not selected. Do not reboot yet.')
    # Stopping Steam alone lets the Game Mode session respawn it and rewrite
    # the wrapper. Stop the graphical login first; SSH remains available.
    subprocess.run(['systemctl', 'stop', 'display-manager.service'], check=True)
    account = pwd.getpwnam('deck')
    subprocess.run(['runuser', '-u', 'deck', '--', 'env', f'XDG_RUNTIME_DIR=/run/user/{account.pw_uid}',
                    'systemctl', '--user', 'mask', '--runtime', '--now', 'steamos-nvidia-native-compositor.service',
                    'steam-launcher.service'], check=True)
    backup = home / ('.steamos-nvidia-032-recovery-' + str(time.time_ns()))
    restore_wrapper(wrapper, backup)
    subprocess.run(['sync', '-f', str(home)], check=True)
    print('READY: previous system selected and original Steam startup restored.')
    print('Backup: ' + str(backup))
    print('Run: sudo systemctl reboot')

@contextlib.contextmanager
def mounted(device, folder, fstype):
    folder.mkdir()
    options = 'ro,rescue=nologreplay' if fstype == 'btrfs' else 'ro,noload' if fstype == 'ext4' else 'ro'
    subprocess.run(['mount', '-o', options, device, str(folder)], check=True)
    try:
        yield folder
    finally:
        if os.path.ismount(folder):
            subprocess.run(['umount', str(folder)], check=True)
        folder.rmdir()

@contextlib.contextmanager
def temporary_mount_directory():
    # Never recursively remove a directory that might still contain a mount.
    folder = Path(tempfile.mkdtemp(prefix='recover032-'))
    try:
        yield folder
    finally:
        try:
            folder.rmdir()
        except OSError:
            print('Mount directory retained for inspection: ' + str(folder), file=sys.stderr)

def partitions(disk):
    if not stat.S_ISBLK(Path(disk).stat().st_mode):
        raise ValueError('Select the whole SteamOS disk, not a file.')
    data = json.loads(run('lsblk', '-J', '-p', '-o', 'NAME,TYPE,FSTYPE,PARTLABEL,MOUNTPOINTS', disk))
    rows = data['blockdevices']
    if len(rows) != 1 or rows[0]['type'] != 'disk':
        raise ValueError('Select the whole SteamOS disk, not one partition.')
    children = rows[0].get('children', [])
    if any(p.get('mountpoints') and any(p['mountpoints']) for p in children):
        raise ValueError('A partition on the selected disk is mounted. Use the USB desktop and unmount the selected disk first.')
    found = {}
    for p in children:
        if p['type'] != 'part' or not p.get('partlabel'):
            continue
        label = p['partlabel']
        if label in found:
            raise ValueError('Duplicate partition labels on the selected disk.')
        found[label] = p
    for label in ('home', 'esp', 'rootfs-A', 'rootfs-B', 'efi-A', 'efi-B'):
        if label not in found:
            raise ValueError('Missing SteamOS partition: ' + label)
    if found['home']['fstype'] != 'ext4' or found['esp']['fstype'] != 'vfat':
        raise ValueError('Unexpected home or ESP filesystem.')
    return found

def offline(disk, apply):
    parts = partitions(disk)
    tool = shutil.which('steamos-bootconf') or shutil.which('holo-bootconf')
    if not tool:
        raise ValueError('Use a SteamOS installer/recovery USB containing steamos-bootconf.')
    with temporary_mount_directory() as temp, contextlib.ExitStack() as stack:
        def attach(label, folder):
            p = parts[label]
            if p['fstype'] not in ('btrfs', 'ext4', 'vfat'):
                raise ValueError('Unexpected filesystem for ' + label)
            return stack.enter_context(mounted(p['name'], temp / folder, p['fstype']))
        home = attach('home', 'home')
        state = read_state(home)
        wrapper = check_wrapper(home)
        previous = attach('rootfs-' + state['source'], 'previous')
        affected = attach('rootfs-' + state['target'], 'affected')
        if json.loads((affected / 'usr/lib/steamos-nvidia/integration-version.json').read_text()) != state['integration']:
            raise ValueError('Affected slot changed after the saved update. Nothing changed.')
        esp = attach('esp', 'esp')
        efi = attach('efi-' + state['source'], 'efi')
        base = previous / 'usr/lib/steamos-nvidia'
        identity = hashlib.sha256((base / 'driver.conf').read_bytes()
            + (previous / 'etc/steamos-atomupd/manifest.json').read_bytes()
            + (base / 'integration-version.json').read_bytes()).hexdigest()
        if identity != state['identity']:
            raise ValueError('Previous slot identity does not match the saved update. Nothing changed.')
        version = json.loads((base / 'integration-version.json').read_text())['version']
        if version != '0.3.1':
            raise ValueError('Previous slot is not 0.3.1. Share the check output for individual recovery.')
        bootargs = [tool, '--conf-dir', str(esp / 'SteamOS/conf'), '--efi-dir', str(efi)]
        available = run(*bootargs, 'list-images').split()
        if state['source'] not in available:
            raise ValueError('Previous system is absent from boot configuration.')
        print('SteamOS disk: ' + disk)
        print('Previous system: slot ' + state['source'] + ', release ' + version)
        print('Only the known Steam startup file and next-boot selection will change.')
        if not apply:
            print('CHECK ONLY. No files or boot selection changed.')
            return
        # Drop the read-only, journal-disabled mount before a normal write mount.
        subprocess.run(['umount', str(home)], check=True)
        subprocess.run(['mount', '-o', 'rw', parts['home']['name'], str(home)], check=True)
        if read_state(home) != state:
            raise ValueError('Update state changed during recovery. Nothing overwritten.')
        check_wrapper(home)
        subprocess.run(['mount', '-o', 'remount,rw', str(esp)], check=True)
        backup = home / ('.steamos-nvidia-032-recovery-' + str(time.time_ns()))
        restore_wrapper(wrapper, backup)
        shutil.copytree(esp / 'SteamOS/conf', backup / 'boot-conf')
        subprocess.run([*bootargs, '--image', state['source'], 'set-mode', 'reboot'], check=True)
        if run(*bootargs, 'selected-image') != state['source']:
            raise ValueError('Could not verify previous-slot selection. Keep the USB session open.')
        subprocess.run(['sync', '-f', str(home)], check=True)
        subprocess.run(['sync', '-f', str(esp)], check=True)
    print('READY: original Steam startup restored and previous system selected.')
    print('Shut down, remove the installer USB, then boot the installed SteamOS disk.')

def main():
    os.environ['PATH'] = '/usr/sbin:/usr/bin:/sbin:/bin'
    os.environ['LC_ALL'] = 'C'
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--disk', help='USB recovery only: whole installed SteamOS disk, e.g. /dev/nvme0n1')
    parser.add_argument('--apply', action='store_true', help='Perform recovery; without this, inspect only')
    args = parser.parse_args()
    if os.getuid() != 0:
        raise ValueError('Run this script with sudo.')
    if args.disk:
        offline(args.disk, args.apply)
    else:
        online(args.apply)

if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        print('STOP: ' + str(error), file=sys.stderr)
        print('Do not reinstall or format anything. Share this error for help.', file=sys.stderr)
        raise SystemExit(1)
