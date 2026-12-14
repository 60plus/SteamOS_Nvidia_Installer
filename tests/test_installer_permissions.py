import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class PermissionPolicy(unittest.TestCase):
    def policy(self, root, context='installed'):
        return subprocess.run(['bash', '-c',
            'source lib/pc-support.sh; chown() { :; }; chroot() { :; }; '
            'pc_install_installer_permissions "$1" "$2"', 'test', str(root), context],
            cwd=ROOT, capture_output=True, text=True)

    def test_recovery_rule_is_removed_by_installed_slot_update_and_not_restored(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            dest = root/'usr/lib/steamos-nvidia/installer'
            dest.mkdir(parents=True)
            (dest/'repair_device.sh').write_text(
                'VENDORED_BIOS_UPDATE=/usr/lib/steamos-nvidia/installer/no-vendored-bios\n'
                'VENDORED_CONTROLLER_UPDATE=/usr/lib/steamos-nvidia/installer/no-vendored-controller\n')
            rule = root/'etc/sudoers.d/zz-steamos-installer'
            result = self.policy(root, 'recovery')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('NOPASSWD:', rule.read_text())
            for _ in range(2):
                result = self.policy(root)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse(rule.exists())
            self.assertTrue((dest.parent/'install-authorized').exists())

    def test_stale_rule_is_removed_even_when_installer_files_are_absent(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp); rule = root/'etc/sudoers.d/zz-steamos-installer'
            rule.parent.mkdir(parents=True); rule.write_text('old rule\n')
            result = self.policy(root)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(rule.exists())

    def recovery_manifest(self, root):
        base = root/'usr/lib/steamos-nvidia'
        installer = base/'installer'
        installer.mkdir(parents=True)
        (installer/'repair_device.sh').write_text(
            'VENDORED_BIOS_UPDATE=/usr/lib/steamos-nvidia/installer/no-vendored-bios\n'
            'VENDORED_CONTROLLER_UPDATE=/usr/lib/steamos-nvidia/installer/no-vendored-controller\n')
        result = self.policy(root, 'recovery')
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = base/'payload.bin'
        payload.write_bytes(b'original shipped payload')
        command = root/'usr/bin/steamos-nvidia-safe-graphics'
        command.parent.mkdir(parents=True)
        command.symlink_to('/usr/lib/steamos-nvidia/safe-graphics.py')
        activation = root/'usr/lib/systemd/user/default.target.wants/steamos-nvidia-bluetooth-resume.service'
        activation.parent.mkdir(parents=True)
        activation.symlink_to('../steamos-nvidia-bluetooth-resume.service')
        paths = ['usr/lib/steamos-nvidia/install-authorized',
                 'usr/lib/steamos-nvidia/installer/repair_device.sh',
                 'usr/lib/steamos-nvidia/payload.bin',
                 'etc/sudoers.d/zz-steamos-installer']
        lines = [hashlib.sha256((root/name).read_bytes()).hexdigest() + '  ' + name + '\n'
                 for name in paths]
        manifest = base/'addons.sha256'
        manifest.write_text(''.join(lines))
        manifest.chmod(0o644)
        return manifest, payload, ''.join(lines[:-1])

    def check_addons(self, root):
        return subprocess.run(['bash', '-c', 'source lib/pc-support.sh; pc_check_addons "$1"',
                               'test', str(root)], cwd=ROOT, capture_output=True, text=True)

    def test_recovery_manifest_transitions_without_rebaselining(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            manifest, _, expected = self.recovery_manifest(root)
            self.assertEqual(self.check_addons(root).returncode, 0)
            for _ in range(2):
                result = self.policy(root, 'installed')
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse((root/'etc/sudoers.d/zz-steamos-installer').exists())
                self.assertEqual(manifest.read_text(), expected)
                self.assertEqual(manifest.stat().st_mode & 0o777, 0o644)
                check = self.check_addons(root)
                self.assertEqual(check.returncode, 0, check.stderr)

    def test_permission_transition_still_rejects_changed_payload(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            manifest, payload, expected = self.recovery_manifest(root)
            payload.write_bytes(b'corrupted before the permission transition')
            result = self.policy(root, 'installed')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(manifest.read_text(), expected)
            check = self.check_addons(root)
            self.assertNotEqual(check.returncode, 0)
            self.assertIn('usr/lib/steamos-nvidia/payload.bin: FAILED', check.stdout)

    def test_recovery_context_keeps_its_manifest_entry(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            manifest, _, _ = self.recovery_manifest(root)
            original = manifest.read_bytes()
            result = self.policy(root, 'recovery')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(manifest.read_bytes(), original)
            self.assertEqual(self.check_addons(root).returncode, 0)
