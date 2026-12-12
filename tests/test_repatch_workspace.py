"""The integration-only path must never create a driver build workspace."""
from pathlib import Path
import tempfile
import unittest

from test_pc_support import REPATCH, ROOT, shell


class RepatchWorkspace(unittest.TestCase):
    def test_clone_is_removed_before_migration_and_driver_rebuild(self):
        stage = (ROOT / 'scripts/driver-stage.sh').read_text()
        tail = 'dd if=' + stage.split('dd if=', 1)[1]
        tail = tail.replace('/usr/lib/rauc/post-install.sh', 'post_install')
        with tempfile.TemporaryDirectory() as tmp:
            clone = Path(tmp) / 'clone.img'
            clone.write_bytes(b'clone fixture')
            result = shell('''set -eu
image="$1"; ORIGINAL_IMAGE="$1"; target_dev=unused; request=unused
dd() { [[ -f "$ORIGINAL_IMAGE" ]]; }
sleep() { :; }; fsfreeze() { :; }; kill() { :; }
post_install() {
  [[ ! -e "$ORIGINAL_IMAGE" && -z "$image" ]] || return 99
  echo 'clone removed before rebuild'
}
''' + tail, str(clone))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('clone removed before rebuild', result.stdout)
            self.assertFalse(clone.exists())

    def test_no_build_allocation_for_integration_or_already_complete_slot(self):
        body = 'NEWROOT=' + REPATCH.split('NEWROOT=', 1)[1].split('PACDB=', 1)[0]
        body = body.replace('[[ -f /usr/lib/steamos-nvidia/installer-update.py ]]',
                            '[[ -f "$TEST_ROOT/updater" ]]')
        body = body.replace('/usr/bin/python3 -I /usr/lib/steamos-nvidia/installer-update.py', 'update_command')
        body = body.replace('/usr/bin/python3 -I /usr/lib/steamos-nvidia/driver-change.py', 'driver_command')
        for mode in ('integration', 'none'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / 'usr/lib/modules/test-neptune-kernel').mkdir(parents=True)
                (root / 'usr/lib/steamos-nvidia').mkdir(parents=True)
                (root / 'usr/lib/steamos-nvidia/pc-support.sh').touch()
                (root / 'updater').touch()
                preamble = '''set -eu
TEST_ROOT="$1"; TEST_MODE="$2"; SUCCESS=0; WAS_RO=0
ROOTDEV=unused; EFIDEV=unused; PARTSET=other
DRIVER_VERSION=test; EXPECTED_XPADNEO=""; TRIM_CUDA=1; FINGERPRINT=test
die() { echo "$*" >&2; exit 1; }; log() { echo "$*"; }
mktemp() {
  [[ "$*" == '-d /tmp/repatch-root.XXXXXX' ]] || { echo 'unexpected allocation' >&2; return 91; }
  echo "$TEST_ROOT"
}
mount() { :; }; mountpoint() { return 1; }; sync() { :; }
btrfs() { if [[ "$1 $2" == 'property get' ]]; then echo ro=true; fi; }
update_command() { if [[ "$1" == request-mode ]]; then echo "$TEST_MODE"; fi; }
driver_command() {
  case "$1" in check-target|mark-ready) return 0;; *) echo 'unexpected build command' >&2; return 92;; esac
}
truncate() { echo 'unexpected build allocation' >&2; return 93; }
mkfs.ext4() { echo 'unexpected format' >&2; return 94; }
pc_check_driver() { :; }; pc_check_addons() { :; }; pc_write_userspace_report() { :; }
pc_write_runtime_info() { :; }; pc_require_space() { :; }; pc_write_complete() { :; }
pc_slot_complete() { return 0; }
'''
                result = shell(preamble + body, tmp, mode)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn('unexpected', result.stderr)
                self.assertIn('Installer tools updated' if mode == 'integration' else
                              'complete driver installation has already been checked', result.stdout)

    def test_cleanup_without_workspace_never_touches_host_mounts(self):
        cleanup = 'cleanup() {\n' + REPATCH.split('cleanup() {\n', 1)[1].split('trap cleanup EXIT', 1)[0]
        with tempfile.TemporaryDirectory() as tmp:
            result = shell('''set -eu
NEWROOT="$1"; WORK=""; MERGED=""; WORKIMG=""; SUCCESS=1; WAS_RO=0
mountpoint() { printf '%s\n' "${*: -1}"; return 0; }
umount() { printf '%s\n' "${*: -1}"; }
btrfs() { :; }; rmdir() { :; }
''' + cleanup + '\ncleanup', tmp)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(result.stdout.splitlines())
            for path in result.stdout.splitlines():
                self.assertTrue(Path(path).is_relative_to(tmp), path)


if __name__ == '__main__':
    unittest.main()
