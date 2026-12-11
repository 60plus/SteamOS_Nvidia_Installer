#!/usr/bin/python3
"""Select reviewed embedded Steam notifications and side menus."""
import argparse
import fcntl
import hashlib
import os
from pathlib import Path
import stat
import signal
import time
import tempfile

ASSET = 'chunk~2dcc5aaf7.js'
ORIGINAL_SHA256 = 'f9606b111203c9140dcdd6fc016a0ee00e4c8406aeb786187c42873f08d071fb'
BEFORE = b'l=s&&a,c=(0,ee.wv)();return o?.IsVRGamepadUIOverlayWindow()'
LEGACY_AFTER = b'l=s&&a,c=!0;return o?.IsVRGamepadUIOverlayWindow()'
# Keep the asset size unchanged; ordinary Steam startup checks file sizes.
# Full client verification or updates may still restore the original asset.
AFTER = b'l=s&&a,c=!0         ;return o?.IsVRGamepadUIOverlayWindow()'
# Steam Deck Stable build 1791918634 moved the Gamepad UI into sp.js.
# The selector still chooses embedded toasts versus a separate BrowserView.
SP_ASSET = 'sp.js'
SP_ORIGINAL_SHA256 = '5a28c25041d07e69cf591a414519e0cf970b6884c1a0106659dcd9f1fb9586f9'
SP_BEFORE = b'be=Tt&&Ct,it=(0,ke.wv)();return Lt?.IsVRGamepadUIOverlayWindow()'
SP_AFTER = b'be=Tt&&Ct,it=!0         ;return Lt?.IsVRGamepadUIOverlayWindow()'
# Steam Deck Stable build 1792618285 retains the same reviewed selector.
SP_OCT21_SHA256 = '692083495994d2b2cf686effd89c11fa987aefa45787cbfa212627c37eda9c7a'
# Steam Deck Beta build 1794536281 renames the same renderer selector.
# Reviewed against the complete client asset; never match this snippet alone.
SP_NOV13_SHA256 = '4b818cd371388e06c66fe8c0bb592b7dfd4a6fb55eb56844d1b360b64aec3046'
SP_NOV13_BEFORE = b'gt=Ut&&Et,kt=(0,xe.wv)();return Tt?.IsVRGamepadUIOverlayWindow()'
SP_NOV13_AFTER = b'gt=Ut&&Et,kt=!0         ;return Tt?.IsVRGamepadUIOverlayWindow()'
# The same reviewed asset contains native embedded Main Menu and Quick Access.
# Select only this branch, after the VR return. Keep the preceding hooks and
# the global underlay capability unchanged. Older profiles retain toasts only.
SP_NOV13_MENU_BEFORE = b'if(Kr.IN_VR)return Wi?void 0:(0,e.jsx)(z2.v_,{loggedIn:Er,ModalManager:xt});if(ri){const en=fr==o1.Ez.Main||fr==o1.Ez.QuickAccess&&!_r;'
SP_NOV13_MENU_AFTER = SP_NOV13_MENU_BEFORE.replace(b'if(ri)', b'if(!0)')
# Client updates can finish well after the launcher starts (218 s observed).
# Keep this below the generated service's TimeoutStartSec by 60 seconds.
STARTUP_WAIT_SECONDS = 900


def digest(data):
    return hashlib.sha256(data).hexdigest()


def read_regular(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise ValueError('Expected a regular file owned by the current user')
        return stream.read(), stat.S_IMODE(info.st_mode)


def replace(path, data, mode):
    fd, name = tempfile.mkstemp(prefix='.notification-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            os.fchmod(stream.fileno(), mode)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def original_for_profile(data, expected, edits, old_after):
    """Accept only an original, a known earlier patch, or the complete patch."""
    if digest(data) == expected:
        return data, 0, False
    # Known earlier releases applied the notification edit alone. Reverse only
    # these ordered prefixes, never arbitrary combinations or menu-only edits.
    for count in range(1, len(edits) + 1):
        restored = data
        for before, after in edits[:count]:
            if restored.count(after) != 1:
                break
            restored = restored.replace(after, before)
        else:
            if digest(restored) == expected:
                return restored, count, False
    if old_after and data.count(old_after) == 1:
        restored = data.replace(old_after, edits[0][0])
        if digest(restored) == expected:
            return restored, 1, True
    return None


def update(steam, state, action):
    """Never infer compatibility from a filename or a matching snippet alone."""
    profiles = [
        (ORIGINAL_SHA256, ((BEFORE, AFTER),), LEGACY_AFTER),
        ('1da08ac81e2ad5c56e868bc7b18cd940d0e990a142fa26bc2445dd9ec7813c98',
         ((b've=Tt&&Lt,ht=(0,Ce.wv)();return Wt?.IsVRGamepadUIOverlayWindow()',
           b've=Tt&&Lt,ht=!0         ;return Wt?.IsVRGamepadUIOverlayWindow()'),), None),
    ]
    # Older sp.js was just an entry point; newer clients embed the UI here.
    # Never fall back to a stale chunk left behind by a client update when
    # sp.js contains that UI. This marker only restricts selection: a complete
    # original (or exactly reversible patched) hash is still required below.
    target = steam / 'steamui' / SP_ASSET
    sp_data = read_regular(target) if target.exists() or target.is_symlink() else None
    if sp_data and b'IsVRGamepadUIOverlayWindow' in sp_data[0]:
        data, mode = sp_data
        profiles = [(expected, ((SP_BEFORE, SP_AFTER),), None)
                    for expected in (SP_ORIGINAL_SHA256, SP_OCT21_SHA256)]
        profiles.append((SP_NOV13_SHA256,
                         ((SP_NOV13_BEFORE, SP_NOV13_AFTER),
                          (SP_NOV13_MENU_BEFORE, SP_NOV13_MENU_AFTER)), None))
    else:
        target = steam / 'steamui' / ASSET
        if not target.exists() and not target.is_symlink():
            return 'unsupported: verified Steam asset is absent'
        data, mode = read_regular(target)
    for expected, edits, old_after in profiles:
        match = original_for_profile(data, expected, edits, old_after)
        if match is not None:
            source, applied, legacy = match
            break
    else:
        return 'unsupported: Steam asset changed; no files modified'
    if action == 'status':
        if len(edits) > 1 and applied:
            return ('embedded notifications and menus active on disk'
                    if applied == len(edits) else
                    'embedded notifications active on disk; menus pending')
        return ('legacy size-changing patch on disk' if legacy else
                'embedded renderer active on disk' if applied else 'original renderer on disk')
    backup = state / (expected + '.original')
    if action == 'restore':
        if not applied:
            return 'already original'
        saved, _ = read_regular(backup)
        if digest(saved) != expected:
            raise ValueError('Backup verification failed; no files modified')
        result = saved
    else:
        result = source
        for before, after in edits:
            if result.count(before) != 1 or after in result:
                raise ValueError('Unexpected renderer selection')
            result = result.replace(before, after)
        if len(result) != len(source):
            raise ValueError('Patch must preserve asset size')
        # Also recover a missing backup for an exactly reversible patch left
        # by an earlier release or test. Never accept a conflicting backup.
        if backup.exists() or backup.is_symlink():
            saved, _ = read_regular(backup)
            if saved != source:
                raise ValueError('Backup verification failed; no files modified')
        else:
            replace(backup, source, 0o600)
        if data == result:
            return 'already patched'
    # Avoid replacing a client update that arrived while preparing the backup.
    if read_regular(target)[0] != data:
        raise ValueError('Steam asset changed during operation; retry at next start')
    replace(target, result, mode)
    if action == 'restore':
        return 'restored original renderer'
    return ('selected embedded notifications and menus' if len(edits) > 1
            else 'selected embedded renderer')



def browser_processes(proc=Path('/proc')):
    found = []
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            if entry.stat().st_uid != os.getuid():
                continue
            argv = (entry / 'cmdline').read_bytes().split(b'\0')
            if (argv and argv[0].split(b'/')[-1] == b'steamwebhelper'
                    and b'-nocrashdialog' in argv
                    and not any(x.startswith(b'--type=') for x in argv)):
                found.append(int(entry.name))
        except (OSError, ValueError):
            continue
    return found


def startup(steam, state):
    # Steam's integrity check runs after ExecStartPre and restores modified UI.
    # Wait for its first browser, apply once, then reload that browser only.
    deadline = time.monotonic() + STARTUP_WAIT_SECONDS
    while time.monotonic() < deadline:
        if (state / 'disabled').exists():
            return 'Steam UI workaround disabled by user'
        pids = browser_processes()
        if len(pids) == 1:
            pid = pids[0]
            fd = os.pidfd_open(pid)
            try:
                time.sleep(2)
                if browser_processes() != [pid]:
                    continue
                with (state / 'lock').open('a') as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    if (state / 'disabled').exists():
                        return 'Steam UI workaround disabled by user'
                    result = update(steam, state, 'apply')
                    if result in ('selected embedded renderer', 'selected embedded notifications and menus'):
                        signal.pidfd_send_signal(fd, signal.SIGTERM)
                        return result + '; reloaded Steam browser once'
                    return result
            finally:
                os.close(fd)
        time.sleep(1)
    return ('Steam UI workaround skipped: Steam browser did not start in '
            f'{STARTUP_WAIT_SECONDS} seconds')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['apply', 'status', 'disable', 'enable', 'startup'], default='status', nargs='?')
    args = parser.parse_args()
    if os.getuid() == 0:
        parser.error('Run as the Steam user, without sudo')
    state = Path.home() / '.local/state/steamos-nvidia/notifications'
    if args.action == 'status':
        print(update(Path.home() / '.local/share/Steam', state, 'status'))
        if (state / 'disabled').exists():
            print('Automatic application disabled by user')
        return
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    if args.action == 'startup':
        print(startup(Path.home() / '.local/share/Steam', state))
        return
    disabled = state / 'disabled'
    with (state / 'lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if args.action == 'disable':
            disabled.touch(mode=0o600)
        elif args.action == 'enable':
            disabled.unlink(missing_ok=True)
        action = {'disable': 'restore', 'enable': 'apply'}.get(args.action, args.action)
        if action == 'apply' and disabled.exists():
            print('Steam UI workaround disabled by user')
            return
        try:
            print(update(Path.home() / '.local/share/Steam', state, action))
        except (OSError, ValueError) as error:
            print('Steam UI workaround skipped: ' + str(error))
            raise SystemExit(1)


if __name__ == '__main__':
    main()
