#!/usr/bin/python3
"""Keep native Steam NVIDIA GPU compositing active across client verification."""
import argparse
import fcntl
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import signal
import stat
import tempfile
import time
import uuid
from contextlib import contextmanager

BASE = Path('/usr/lib/steamos-nvidia')
ARTIFACT = BASE / 'native-compositor'
HOME = Path.home()
RUNTIME = HOME / '.local/share/steamos-nvidia/gpu'
STEAM = HOME / '.local/share/Steam'
WRAPPER = STEAM / 'steamrt64/steamwebhelper.sh'
STATE = HOME / '.local/state/steamos-nvidia/native-compositor'
ORIGINAL_WRAPPER = b'#!/bin/bash\n\nset -eu\n\nDIR="$(dirname "$0")"\ncd "${DIR}"\n\nexec ./steamwebhelper "$@"\n'
FAILURE_LIMIT = 2
START_TIMEOUT = 600
STABLE_SECONDS = 30


def digest(data):
    return hashlib.sha256(data).hexdigest()


def enabled():
    try:
        version = json.loads((BASE / 'integration-version.json').read_text())['version']
        match = re.fullmatch(r'(\d+)\.(\d+)\.(\d+)(?:-[0-9A-Za-z.-]+)?', version)
        return bool(match and tuple(map(int, match.groups())) >= (0, 3, 2))
    except (OSError, ValueError, KeyError, TypeError):
        return False


def read_owned(path, limit=32 * 1024 * 1024):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_size > limit:
            raise ValueError('Unexpected file owner, type or size: ' + str(path))
        return stream.read(), stat.S_IMODE(info.st_mode)


def atomic(path, data, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix='.native-gpu-', dir=path.parent)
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


def save(name, data):
    atomic(STATE / name, (json.dumps(data, indent=2) + '\n').encode())


def configuration_key():
    """Retry a held configuration only when Steam or this integration changes."""
    parts = []
    for path in (ARTIFACT / 'native-compositor-build.json', BASE / 'gpu-helper.sh',
                 BASE / 'gpu-launcher.sh', Path(__file__)):
        try:
            parts.append(digest(path.read_bytes()))
        except FileNotFoundError:
            parts.append('missing:' + path.name)
    # Stat the large browser binary instead of hashing it on every watch tick.
    try:
        s = (STEAM / 'steamrt64/steamwebhelper').stat()
        parts.append([s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns])
    except FileNotFoundError:
        parts.append('browser-not-unpacked')
    return digest(json.dumps(parts).encode())


@contextmanager
def guard_lock():
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(STATE / 'startup.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'a') as lock:
        info = os.fstat(lock.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise ValueError('Unexpected startup lock')
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def valid_attempt(attempt):
    return (isinstance(attempt, dict) and isinstance(attempt.get('id'), str)
            and type(attempt.get('started')) in (float, int) and math.isfinite(attempt['started'])
            and type(attempt.get('counted')) is bool
            and type(attempt.get('parent')) is int and attempt['parent'] > 0
            and isinstance(attempt.get('parent_start'), str))


def startup_state():
    """Read/refresh under guard_lock in production callers."""
    key = configuration_key()
    try:
        value = json.loads(read_owned(STATE / 'startup.json', 16384)[0])
    except FileNotFoundError:
        value = {}
    if not isinstance(value, dict):
        raise ValueError('Invalid startup state')
    if value.get('configuration') != key:
        fresh = {'configuration': key, 'failures': 0, 'attempt': None}
        attempt = value.get('attempt')
        if (valid_attempt(attempt) and attempt['parent_start']
                and process_start(attempt['parent']) == attempt['parent_start']):
            # Steam may unpack a new browser after prepare-launch. Keep watching
            # that launch, giving the new binary its own full bootstrap window.
            fresh['attempt'] = {**attempt, 'id': uuid.uuid4().hex,
                                'started': time.monotonic(), 'counted': False}
        save('startup.json', fresh)
        return fresh
    if type(value.get('failures')) is not int or not 0 <= value['failures'] <= FAILURE_LIMIT:
        raise ValueError('Invalid startup failure count')
    attempt = value.get('attempt')
    if attempt is not None and not valid_attempt(attempt):
        raise ValueError('Invalid startup attempt')
    return value


def process_start(pid):
    try:
        boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        return boot + ':' + Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[19]
    except (OSError, IndexError):
        return ''


def begin_attempt(value):
    parent = os.getppid()
    value['attempt'] = {'id': uuid.uuid4().hex, 'started': time.monotonic(), 'counted': False,
                        'parent': parent, 'parent_start': process_start(parent)}
    save('startup.json', value)


def no_browser_deadline(value):
    attempt = value.get('attempt')
    return bool(attempt and not attempt['counted'] and attempt['parent_start']
                and process_start(attempt['parent']) == attempt['parent_start']
                and time.monotonic() - attempt['started'] >= START_TIMEOUT)


def startup_succeeded():
    with guard_lock():
        value = startup_state()
        value.update(failures=0, attempt=None)
        value.pop('reason', None)
        save('startup.json', value)


def fallback(reason, browser=None):
    with guard_lock():
        value = startup_state()
        attempt = value.get('attempt')
        if not attempt or not attempt['counted']:
            value['failures'] = min(FAILURE_LIMIT, value['failures'] + 1)
        if attempt:
            attempt['counted'] = True
        value['reason'] = reason
        try:
            save('startup.json', value)
        finally:
            restore_vendor_wrapper()
    # Only the browser we observed may be reloaded, never a game or all Steam
    # processes. The restored vendor wrapper starts without our preload.
    if browser:
        browser_reload(browser)
    status = {'mode': 'vendor', 'phase': 'stock-fallback', 'reason': reason,
              'failures': value['failures'], 'held': value['failures'] >= FAILURE_LIMIT,
              'updated': time.time()}
    save('status.json', status)
    print(json.dumps(status), flush=True)


def reset_fallback():
    with guard_lock():
        save('startup.json', {'configuration': configuration_key(), 'failures': 0, 'attempt': None})
    print('Startup fallback cleared. Restart the Steam session to retry GPU compositing.')


def wrapper_bytes():
    stub = b'#!/bin/bash\nexec "$HOME/.local/share/steamos-nvidia/gpu/launch" "$@"\n'
    assert len(stub) + 2 <= len(ORIGINAL_WRAPPER)
    return stub + b'#' + b' ' * (len(ORIGINAL_WRAPPER) - len(stub) - 2) + b'\n'


def classify_wrapper(data):
    if data == ORIGINAL_WRAPPER:
        return 'vendor'
    if data == wrapper_bytes():
        return 'managed'
    old = b'#!/bin/bash\nexec /usr/lib/steamos-nvidia/gpu-helper.sh "$@"\n'
    old += b'#' + b' ' * (len(ORIGINAL_WRAPPER) - len(old) - 2) + b'\n'
    if data == old:
        return 'managed-host-path'
    return 'unknown'


def ensure_wrapper():
    data, mode = read_owned(WRAPPER, 16384)
    kind = classify_wrapper(data)
    if kind == 'unknown':
        raise ValueError('Unreviewed Steam wrapper; kept unchanged')
    if kind in ('vendor', 'managed-host-path'):
        if read_owned(WRAPPER, 16384)[0] != data:
            return False
        atomic(WRAPPER, wrapper_bytes(), mode)
        return True
    return False


def verify_payload():
    manifest = json.loads((ARTIFACT / 'native-compositor-build.json').read_text())
    expected_names = {'steamwebhelper-nv-tfp-vk.so', 'nvtfp-helper'}
    if set(manifest['files']) != expected_names:
        raise ValueError('Incomplete native compositor artifact')
    payload = {}
    for name, expected in manifest['files'].items():
        path = ARTIFACT / name
        data = path.read_bytes()
        if path.is_symlink() or digest(data) != expected:
            raise ValueError('Native compositor checksum mismatch: ' + name)
        payload[name] = data
    helper = BASE / 'gpu-helper.sh'
    if helper.is_symlink():
        raise ValueError('Unexpected GPU helper symlink')
    payload['launch'] = helper.read_bytes()
    return payload


def ensure_runtime():
    # Host /usr is replaced inside pressure-vessel. /home is shared with the
    # Steam container, including its spawned GPU helper and dynamic loader.
    payload = verify_payload()
    RUNTIME.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = RUNTIME.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise ValueError('Unexpected native GPU runtime directory')
    RUNTIME.chmod(0o700)
    for name in ('steamwebhelper-nv-tfp-vk.so', 'nvtfp-helper', 'launch'):
        path = RUNTIME / name
        mode = 0o644 if name.endswith('.so') else 0o755
        try:
            current, current_mode = read_owned(path)
        except FileNotFoundError:
            current, current_mode = None, None
        if current != payload[name] or current_mode != mode:
            atomic(path, payload[name], mode)
    save('runtime.json', {'directory': str(RUNTIME),
                          'files': {name: digest(data) for name, data in payload.items()}})


def restore_vendor_wrapper():
    try:
        data, mode = read_owned(WRAPPER, 16384)
    except FileNotFoundError:
        return
    if classify_wrapper(data) in ('managed', 'managed-host-path'):
        atomic(WRAPPER, ORIGINAL_WRAPPER, mode)


def process_snapshot():
    found = []
    for p in Path('/proc').glob('[0-9]*'):
        try:
            if p.stat().st_uid != os.getuid():
                continue
            args = (p / 'cmdline').read_bytes().split(b'\0')
            if not args or Path(os.fsdecode(args[0])).name != 'steamwebhelper':
                continue
            env = dict(x.split(b'=', 1) for x in (p / 'environ').read_bytes().split(b'\0') if b'=' in x)
            kind = next((os.fsdecode(x) for x in args if x.startswith(b'--type=')), 'main')
            maps = (p / 'maps').read_text()
            parent = next((os.fsdecode(x).split('=', 1)[1] for x in args if x.startswith(b'-steampid=')), 'unknown')
            fields = (p / 'stat').read_text().rsplit(')', 1)[1].split()
            found.append({'pid': int(p.name), 'start': fields[19], 'parent': parent, 'type': kind,
                          'managed_session': env.get(b'STEAMOS_NVIDIA_GPU_SESSION') == b'1',
                          'shim': str(RUNTIME / 'steamwebhelper-nv-tfp-vk.so') in maps,
                          'xcomposite': b'-use_xcomposite_workaround' in args})
        except (OSError, ValueError, IndexError):
            continue
    return found


def browser_reload(expected):
    current = [p for p in process_snapshot() if p['type'] == 'main']
    if len(current) != 1 or any(current[0][k] != expected[k] for k in ('pid', 'start')):
        return False
    fd = os.pidfd_open(expected['pid'])
    try:
        signal.pidfd_send_signal(fd, signal.SIGTERM)
    finally:
        os.close(fd)
    return True


def health_for(pid):
    try:
        value = json.loads(read_owned(STATE / 'health' / f'{pid}.json', 4096)[0])
        if value.get('pid') != pid:
            raise ValueError('Health PID mismatch')
        for key in ('gpu', 'cpu', 'gpu_fail', 'updated'):
            if not isinstance(value.get(key), int) or value[key] < 0:
                raise ValueError('Invalid health counters')
        return value
    except (FileNotFoundError, ValueError):
        return None


def _prepare_launch():
    ensure_runtime()
    spec = importlib.util.spec_from_file_location('legacy_ui_migration', BASE / 'legacy-ui-migration.py')
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    restored = migration.restore(STEAM)
    if restored:
        save('migration.json', {'restored': restored, 'updated': time.time()})
    try:
        ensure_wrapper()
    except FileNotFoundError:
        pass  # Steam Runtime may not have been unpacked by the bootstrap yet.


def prepare_launch():
    try:
        with guard_lock():
            value = startup_state()
            if value['failures'] >= FAILURE_LIMIT:
                restore_vendor_wrapper()
                save('status.json', {'mode': 'vendor', 'phase': 'stock-fallback',
                                    'reason': value.get('reason'), 'held': True, 'updated': time.time()})
                return False
            _prepare_launch()
            # The runtime may just have been unpacked while preparing it.
            begin_attempt(startup_state())
        return True
    except Exception:
        # A failed preparation must not leave a known broken startup wrapper.
        # The launcher can then start the vendor UI and report the GPU error.
        restore_vendor_wrapper()
        raise


def report_problem(reason):
    value = {'mode': 'native', 'phase': 'needs-attention', 'reason': reason, 'updated': time.time()}
    save('status.json', value)
    print(json.dumps(value), flush=True)


def watch():
    if not enabled():
        save('status.json', {'phase': 'inactive-release', 'updated': time.time()})
        return
    try:
        ensure_runtime()
    except Exception as error:
        report_problem(str(error))
        return
    with (STATE / 'watch.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        previous = None
        since = time.monotonic()
        attempts = {}
        last = None
        unknown_since = None
        healthy_since = None
        health_accepted = False
        browser_seen_at = time.time()
        while enabled():
            try:
                with guard_lock():
                    value = startup_state()
                if value['failures'] >= FAILURE_LIMIT:
                    restore_vendor_wrapper()
                    return
                mains = [p for p in process_snapshot() if p['type'] == 'main' and p['managed_session']]
                status = {'mode': 'native', 'phase': 'waiting-for-game-mode'}
                if len(mains) == 1:
                    p = mains[0]
                    key = (p['pid'], p['start'])
                    if key != previous:
                        previous = key
                        since = time.monotonic()
                        healthy_since = None
                        health_accepted = False
                        browser_seen_at = time.time()
                    status.update({'pid': p['pid'], 'phase': 'starting'})
                    if time.monotonic() - since >= 2:
                        try:
                            replaced = ensure_wrapper()
                            unknown_since = None
                        except ValueError:
                            if unknown_since is None:
                                unknown_since = time.monotonic()
                            if time.monotonic() - unknown_since > 15:
                                raise
                            save('status.json', {'mode': 'native', 'phase': 'waiting-for-wrapper-verification', 'updated': time.time()})
                            time.sleep(2)
                            continue
                        if p['shim']:
                            health = health_for(p['pid'])
                            if health and not browser_seen_at - 5 <= health['updated'] <= time.time() + 5:
                                health = None  # A PID or health file can survive a previous boot.
                            if health and (health['cpu'] or health['gpu_fail']):
                                if health_accepted:
                                    report_problem('gpu-copy-error')
                                else:
                                    fallback('gpu-copy-error', p)
                                return
                            status.update({'phase': 'active' if health and health['gpu'] else 'waiting-for-first-gpu-copy', 'health': health})
                            if health and health['gpu']:
                                attempts[p['parent']] = 0
                                if healthy_since is None:
                                    healthy_since = time.monotonic()
                                if not health_accepted and time.monotonic() - healthy_since >= STABLE_SECONDS:
                                    startup_succeeded()
                                    health_accepted = True
                            if (not health or not health['gpu']) and time.monotonic() - since > 120:
                                fallback('missing-gpu-health', p)
                                return
                        else:
                            parent = p['parent']
                            if attempts.get(parent, 0) >= 2:
                                fallback('browser-reload-limit', p)
                                return
                            attempts[parent] = attempts.get(parent, 0) + 1
                            if browser_reload(p):
                                status.update({'phase': 'reloading-after-steam-verification', 'reloads': attempts[parent]})
                                save('last-repair.json', {'pid': p['pid'], 'time': time.time(), 'wrapper_replaced': replaced})
                                previous = None
                elif len(mains) > 1:
                    status['phase'] = 'waiting-for-single-main-browser'
                else:
                    previous = None
                    healthy_since = None
                    if no_browser_deadline(value):
                        fallback('main-browser-did-not-start')
                        return
                if status != last:
                    save('status.json', {'updated': time.time(), **status})
                    print(json.dumps(status), flush=True)
                    last = status
            except FileNotFoundError:
                save('status.json', {'mode': 'native', 'phase': 'waiting-for-steam-files', 'updated': time.time()})
            except Exception as error:
                report_problem(str(error))
                return
            time.sleep(2)


def status():
    try:
        value = json.loads(read_owned(STATE / 'status.json', 16384)[0])
    except FileNotFoundError:
        value = None
    try:
        wrapper = classify_wrapper(read_owned(WRAPPER, 16384)[0])
    except FileNotFoundError:
        wrapper = 'not-present'
    print(json.dumps({'enabled': enabled(), 'supervisor': value, 'processes': process_snapshot(), 'wrapper': wrapper}, indent=2))


if __name__ == '__main__':
    if os.getuid() == 0:
        raise SystemExit('Run as the Steam user, without sudo')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['enabled', 'prepare-launch', 'watch', 'status', 'reset-fallback'])
    action = parser.parse_args().action
    if action == 'enabled':
        raise SystemExit(0 if enabled() else 1)
    STATE.mkdir(parents=True, exist_ok=True)
    STATE.chmod(0o700)
    (STATE / 'health').mkdir(mode=0o700, exist_ok=True)
    (STATE / 'health').chmod(0o700)
    result = globals()[action.replace('-', '_')]()
    if action == 'prepare-launch' and result is False:
        raise SystemExit(1)
