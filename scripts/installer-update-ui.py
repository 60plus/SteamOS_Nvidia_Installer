#!/usr/bin/python3 -I
"""Desktop interface for project integration releases."""
import argparse
import html
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

BASE = Path('/usr/lib/steamos-nvidia')
TITLE = 'SteamOS NVIDIA Installer Update'
TOOL = '/usr/bin/steamos-nvidia-installer-update'


def summarise(notes, lines=14, chars=900):
    """Bound what the confirmation window shows of the release notes.

    Zenity grows a dialog to fit its text and ignores --height, so the 0.1.6
    notes pushed Continue and Cancel off the bottom of a 1440p screen and the
    window could not be answered at all. Measured on 2026-09-26. Keep the first
    lines, say how many are left, and point at the release page for the rest.

    Notes are not always a list of short lines. When the first line alone is
    over the character budget, which is what a paragraph looks like, nothing
    fits and this used to return the marker by itself: a confirmation window
    with not one word about the update in it. That first line is cut instead.
    The 0.2.1 notes carry a 1200 character line, so the margin was one
    paragraph of ordering.
    """
    body = notes.strip().splitlines()
    kept, used = [], 0
    for line in body:
        if len(kept) >= lines or used + len(line) + 1 > chars:
            break
        kept.append(line)
        used += len(line) + 1
    if len(kept) == len(body):
        return notes.strip()
    if not kept:
        # The first line alone is longer than the budget, which is what notes
        # written as one paragraph look like. Returning the marker on its own
        # would ask for a decision on an update with nothing said about it.
        kept = [body[0][:chars - 3].rstrip() + '...']
    remaining = len(body) - len(kept)
    if remaining > 0:
        tail = ('[' + str(remaining) + ' more line' +
                ('' if remaining == 1 else 's') +
                '. The full notes are on the release page.]')
    else:
        tail = '[Shortened. The full notes are on the release page.]'
    return '\n'.join(kept).rstrip() + '\n\n' + tail


def dialog(kind, text, *options):
    command = ['zenity', kind, '--title', TITLE, '--width', '860', '--height', '440',
               '--text', html.escape(text), *options]
    result = subprocess.run(command, text=True, capture_output=True)
    if result.returncode not in (0, 1):
        raise ValueError(result.stderr.strip() or 'Could not open the update window')
    return result


def worker(action, tag, sha):
    args = [TOOL, action] + ([tag, sha] if action == 'install' else [])
    print('Updates installer tools and fixes. The selected NVIDIA driver is retained.', flush=True)
    print('Preparation may look paused while copying the system or compiling. Please wait and keep the PC on.', flush=True)
    result = subprocess.run(['sudo', 'systemd-run', '--unit=steamos-installer-update',
                             '--collect', '--wait', '--pipe', *args])
    if result.returncode:
        dialog('--error', 'The operation failed. Read this terminal output. The failed update must not be selected manually.')
        return result.returncode
    if dialog('--question', 'System prepared. Restart now to use it?', '--ok-label', 'Restart', '--cancel-label', 'Later').returncode == 0:
        subprocess.run(['systemctl', 'reboot'], check=True)
    return 0


def main():
    parser = argparse.ArgumentParser(description=TITLE)
    parser.add_argument('--shortcut', action='store_true')
    parser.add_argument('--run', choices=['install', 'rollback'])
    parser.add_argument('tag', nargs='?', default='')
    parser.add_argument('sha', nargs='?', default='')
    args = parser.parse_args()
    if args.shortcut:
        if 'VARIANT_ID=steamdeck-oobe' not in Path('/etc/os-release').read_text():
            folder = subprocess.check_output(['xdg-user-dir', 'DESKTOP'], text=True).strip()
            if folder and Path(folder).is_absolute() and Path(folder).is_dir():
                target = Path(folder) / (TITLE + '.desktop')
                if not target.exists():
                    shutil.copyfile('/usr/share/applications/steamos-installer-update.desktop', target)
                    target.chmod(0o755)
        return 0
    if args.run:
        return worker(args.run, args.tag, args.sha)
    if 'VARIANT_ID=steamdeck-oobe' in Path('/etc/os-release').read_text():
        raise ValueError('Open this tool in the installed system, not the installer USB')
    config = json.loads((BASE / 'installer-update-source.json').read_text())
    choice = dialog('--list', 'Updates installer tools and fixes without reinstalling SteamOS.\nSource: ' + config['name'],
                    '--column', 'Action', 'Check for updates', 'Return to previous system')
    if choice.returncode:
        return 0
    action, tag, sha = 'rollback', '', ''
    if choice.stdout.strip() == 'Check for updates':
        progress = subprocess.Popen(['zenity', '--progress', '--pulsate', '--no-cancel', '--auto-close',
                                     '--title', TITLE, '--text', 'Checking signed release information...', '--width', '600'],
                                    stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            result = subprocess.run([TOOL, 'check'], text=True, capture_output=True)
        finally:
            progress.terminate(); progress.wait()
        if result.returncode:
            raise ValueError(result.stderr.strip() or 'Could not check for updates')
        release = json.loads(result.stdout)
        # The check decides what to offer, because it is the side that knows how versions
        # order and which files are on disk. A check too old to say falls back to equality.
        decision = release.get('offer') or ('none' if release['installed'] == release['version'] else 'install')
        if decision == 'none':
            dialog('--info', 'Installer tools are up to date: ' + release['installed'])
            return 0
        if decision == 'repair':
            # Say what differs, never why. A file can be absent or hold other bytes for more
            # than one reason, including an image that legitimately carried another build of
            # the same version, so claiming a cause here would sometimes be wrong.
            head = ('Installed tools: ' + release['installed'] +
                    '\nThis release is already installed, but these files it carries do not match it '
                    'on this system:\n  ' +
                    '\n  '.join(release.get('missing') or []) +
                    '\n\nInstalling this release again puts the signed copies in place. One way this '
                    'happens is an update applied by tools too old to know those names, which skip '
                    'them and leave the system reporting itself up to date.')
        else:
            head = 'Installed tools: ' + release['installed'] + '\nAvailable: ' + release['version']
        text = (head +
                '\nSource: ' + release['source'] +
                ('\nRelease page: ' + release['page'] if release.get('page') else '') +
                '\n\n' + summarise(release['notes']) +
                '\n\nPreparation replaces the inactive OS slot. Free /home space required: 6 GiB for a 5 GiB root slot, 10 GiB for an 8 GiB slot, or the slot size + 2 GiB for larger slots. '
                'Finish pending OS updates and reboot first. The operation may look paused; please wait.')
        action, tag, sha = 'install', release['tag'], release['manifest_sha256']
    else:
        text = 'Return to the system before the last driver or installer update? Games and shared home data are not rolled back. The previous slot must still be available.'
    if dialog('--question', text, '--ok-label', 'Continue', '--cancel-label', 'Cancel').returncode:
        return 0
    return subprocess.call(['konsole', '--hold', '-e', '/usr/bin/python3', '-I',
                            str(BASE / 'installer-update-ui.py'), '--run', action, tag, sha])


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (ValueError, KeyError, OSError, subprocess.SubprocessError) as error:
        dialog('--error', str(error))
        sys.exit(1)
