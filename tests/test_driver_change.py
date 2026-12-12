import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('driver_change', Path(__file__).parents[1] / 'scripts/driver-change.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

CURRENT = dict(DRIVER_SPEC='610.57.04-1', DRIVER_VERSION='610.57.04-1', PKG_URLS='',
               ADD_XPADNEO='0', XPADNEO_VERSION='v0.10.4', XPADNEO_SHA256='', TRIM_CUDA='1')
BUILD = dict(product='steamos', release='holo', variant='steamdeck', arch='amd64', version='3.8.16', buildid='20260716.1')

class DriverChange(unittest.TestCase):
    def test_repatch_forces_install_and_checks_requested_module_version(self):
        from test_pc_support import REPATCH
        self.assertIn('dkms install --force -m nvidia -v ${DRIVER_VERSION%-*}', REPATCH)
        self.assertIn('pc_check_module "$MERGED" "$KVER" "$module" "${DRIVER_VERSION%-*}"', REPATCH)
        self.assertLess(REPATCH.index('dkms install --force'), REPATCH.index('pc_copy_update_payload'))

    def test_reads_saved_config_with_sha256_field(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'driver.conf'
            path.write_text('XPADNEO_SHA256=""\nTRIM_CUDA=1\n')
            self.assertEqual(m.read_config(path), {'XPADNEO_SHA256': '', 'TRIM_CUDA': '1'})

    def test_exact_version_and_companion_version(self):
        def fetch(*args, **kwargs):
            package = args[-1].strip('/').split('/')[-1]
            return ''.join(f'{package}-{v}-x86_64.pkg.tar.zst ' for v in ['610.57.04-1', '610.57.04-2', '610.99.0-1'])
        with patch.object(m, 'run', side_effect=fetch):
            result = m.resolve('610.57.04-1', CURRENT)
        self.assertIn('nvidia-utils-610.57.04-1-x86_64', result)
        self.assertIn('nvidia-open-dkms-610.57.04-2-x86_64', result)
        self.assertNotIn('610.99', result)

    def test_bad_versions_never_fetch(self):
        with patch.object(m, 'run') as run:
            for version in ['latest', '610', '../610.1-1', '610.1-1;id', '610.1-1\n']:
                with self.assertRaises(ValueError):
                    m.resolve(version, CURRENT)
            run.assert_not_called()

    def test_missing_companion_and_nonarchive_support_rejected(self):
        with patch.object(m, 'run', return_value=''):
            with self.assertRaises(ValueError):
                m.resolve('610.57.04-1', CURRENT)
        with patch.object(m, 'run', return_value=' '.join(f'{p}-610.57.04-1-x86_64.pkg.tar.zst' for p in m.CORE)):
            with self.assertRaises(ValueError):
                m.resolve('610.57.04-1', dict(CURRENT, PKG_URLS='http://untrusted/file'))

    def test_target_build_must_match_every_manifest_field(self):
        with tempfile.TemporaryDirectory() as tmp:
            request = Path(tmp)
            with patch.object(m, 'REQUEST', request), patch.object(m, 'request_config'), patch.object(m, 'private_read', return_value=json.dumps({'manifest': BUILD})), patch.object(m, 'write_json') as write:
                for field in BUILD:
                    with patch.object(m, 'manifest', return_value=dict(BUILD, **{field: 'different'})):
                        with self.assertRaises(ValueError):
                            m.check_target('/target')
                write.assert_not_called()
                with patch.object(m, 'manifest', return_value=BUILD):
                    m.check_target('/target')
                write.assert_called_once()

    def test_updater_rejection_does_not_disable_unrelated_slot(self):
        self.install_failure(started=False)

    def test_repair_failure_keeps_target_disabled(self):
        self.install_failure(started=True)

    def install_failure(self, started):
        with tempfile.TemporaryDirectory() as tmp:
            request = Path(tmp) / 'request'
            def run(*args, **kwargs):
                if args == ('steamos-bootconf', 'selected-image'):
                    return 'A'
                if args == ('atomupd-manager', 'get-update-status'):
                    return 'idle'
                if args == ('blockdev', '--getsize64', '/dev/disk/by-partsets/other/rootfs'):
                    return str(5 * 1024**3)
                if args == ('unshare', '--mount', '--propagation', 'slave', '/usr/lib/steamos-nvidia/driver-stage.sh'):
                    if started:
                        (request / 'started.json').touch()
                    raise ValueError('test failure')
                return ''
            original_read = Path.read_text
            def read(path, *args, **kwargs):
                if str(path) == '/usr/lib/rauc/post-install.sh':
                    return '# steamos-nvidia shared-update-hook v1'
                return original_read(path, *args, **kwargs)
            with patch.object(m, 'REQUEST', request), patch.object(m, 'STATE', Path(tmp)), patch.object(m, 'boot_slot', return_value='A'), patch.object(m, 'run', side_effect=run), patch.object(m, 'private_dir', side_effect=lambda p: p.mkdir(exist_ok=True)), patch.object(m, 'manifest', return_value=BUILD), patch.object(m, 'resolve', return_value='pin'), patch.object(m, 'read_config', return_value=CURRENT), patch.object(m, 'identity', return_value='old'), patch.object(m.shutil, 'disk_usage') as usage, patch.object(m, 'protect') as protect, patch.object(Path, 'read_text', read):
                usage.return_value.free = 20 * 1024**3
                with self.assertRaises(ValueError):
                    m.install('610.57.04-1')
                self.assertEqual(protect.called, started)
                self.assertFalse(request.exists())
                self.assertEqual(json.loads((Path(tmp) / 'last.json').read_text())['status'], 'failed')

    def test_cancel_rejects_replaced_candidate(self):
        state = dict(status='ready', source='A', target='B', identity='original', manifest=BUILD, config_sha256='expected')
        with patch.object(m, 'private_read', return_value=json.dumps(state)), patch.object(m, 'boot_slot', return_value='A'), patch.object(m, 'identity', return_value='original'), patch.object(m, 'run', return_value=json.dumps({'sha': 'other', 'manifest': BUILD})), patch.object(m, 'protect') as protect:
            with self.assertRaises(ValueError):
                m.rollback()
            protect.assert_not_called()

    def test_cancel_marks_rollback_selected(self):
        state = dict(status='ready', source='A', target='B', identity='original', manifest=BUILD, config_sha256='expected')
        with patch.object(m, 'private_read', return_value=json.dumps(state)), patch.object(m, 'boot_slot', return_value='A'), patch.object(m, 'identity', return_value='original'), patch.object(m, 'run', return_value=json.dumps({'sha': 'expected', 'manifest': BUILD})), patch.object(m, 'protect') as protect, patch.object(m, 'write_json') as write:
            m.rollback()
            protect.assert_called_once_with('B')
            self.assertEqual(write.call_args.args[1]['status'], 'rollback-selected')

    def test_stale_rollback_refused_without_boot_changes(self):
        state = dict(status='ready', source='A', target='B', identity='original', manifest=BUILD)
        with patch.object(m, 'private_read', return_value=json.dumps(state)), patch.object(m, 'boot_slot', return_value='A'), patch.object(m, 'identity', return_value='changed'), patch.object(m, 'run') as run:
            with self.assertRaises(ValueError):
                m.rollback()
            run.assert_not_called()

class DriverSpace(unittest.TestCase):
    def test_requirement_tracks_5_and_8_gib_roots_and_rounds_up(self):
        gib = 1024**3
        for integration, size, expected in ((True, 5 * gib, 6 * gib), (True, 8 * gib, 10 * gib),
                                           (True, 5 * gib + 1, 6 * gib + m.MIB),
                                           (True, 8 * gib + 1, 10 * gib + m.MIB),
                                           (False, 5 * gib, 9 * gib), (False, 8 * gib, 10 * gib),
                                           (False, 7 * gib, 9 * gib),
                                           (True, 12 * gib, 14 * gib), (False, 12 * gib, 14 * gib)):
            with self.subTest(size=size, integration=integration):
                self.assertEqual(m.required_home_space(str(size), integration=integration), expected)

    def test_invalid_or_undersized_partition_is_rejected(self):
        for value in ('', 'unknown', '-1', '0', str(2 * 1024**3 - 1), '5G', '123\n456'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                m.required_home_space(value)

    def test_both_space_boundaries(self):
        for root_gib, integration, needed in ((5, True, 6), (8, True, 10), (5, False, 9), (8, False, 10)):
            required = needed * 1024**3
            with self.subTest(root_gib=root_gib, integration=integration), patch.object(m.shutil, 'disk_usage') as usage:
                usage.return_value.free = required - 1
                with self.assertRaisesRegex(ValueError, f'need at least {required // m.MIB} MiB'):
                    m.check_home_space(str(root_gib * 1024**3), integration=integration)
                usage.return_value.free = required
                m.check_home_space(str(root_gib * 1024**3), integration=integration)
                usage.assert_called_with('/home')

    def test_early_check_reads_actual_inactive_partition(self):
        with patch.object(m, 'run', return_value=str(8 * 1024**3)) as run, patch.object(m.shutil, 'disk_usage') as usage:
            usage.return_value.free = 8 * 1024**3
            with self.assertRaisesRegex(ValueError, '10240 MiB'):
                m.check_home_space()
            run.assert_called_once_with('blockdev', '--getsize64', '/dev/disk/by-partsets/other/rootfs')

    def test_insufficient_space_stops_before_network_transaction_or_slot_write(self):
        for integration, free, needed in ((False, 8, 9216), (True, 5, 6144)):
            with self.subTest(free=free), tempfile.TemporaryDirectory() as tmp:
                replies = iter(('A', 'idle', str(5 * 1024**3)))
                with patch.object(m, 'REQUEST', Path(tmp) / 'request'), patch.object(m, 'boot_slot', return_value='A'), patch.object(m, 'run', side_effect=lambda *a, **kw: next(replies)) as run, patch.object(Path, 'read_text', return_value='# steamos-nvidia shared-update-hook v1'), patch.object(m.shutil, 'disk_usage') as usage, patch.object(m, 'resolve') as resolve, patch.object(m, 'private_dir') as private_dir, patch.object(m, 'protect') as protect:
                    usage.return_value.free = free * 1024**3
                    with self.assertRaisesRegex(ValueError, f'{needed} MiB'):
                        m.install('620.73.04-1', integration={'version': 'test'} if integration else None)
                    resolve.assert_not_called()
                    private_dir.assert_not_called()
                    protect.assert_not_called()
                    self.assertEqual(run.call_count, 3)

    def test_stage_rechecks_space_before_creating_or_writing_the_image(self):
        # Run the real staging preflight against the common Python command,
        # with filesystem capacity and blockdev replaced by test fixtures.
        import shlex
        import sys
        from test_pc_support import ROOT, shell
        stage = (ROOT / 'scripts/driver-stage.sh').read_text()
        preflight = stage.split('bytes=$(blockdev', 1)[1].split('# Mask RAUC', 1)[0]
        preflight = 'bytes=$(blockdev' + preflight
        with tempfile.TemporaryDirectory() as tmp:
            wrapper = Path(tmp) / 'check.py'
            wrapper.write_text('''import importlib.util, json, os, sys
from unittest.mock import patch
spec = importlib.util.spec_from_file_location('driver_change', sys.argv.pop(1))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
request = {'integration': {'version': 'test'}} if os.environ['TEST_INTEGRATION'] == '1' else {}
with patch.object(m.os, 'geteuid', return_value=0), patch.object(m.shutil, 'disk_usage') as usage, patch.object(m, 'request_config'), patch.object(m, 'private_read', return_value=json.dumps(request)):
    usage.return_value.free = int(os.environ['TEST_FREE_BYTES'])
    m.main()
''')
            command = ' '.join(shlex.quote(s) for s in (sys.executable, str(wrapper), str(ROOT / 'scripts/driver-change.py')))
            preflight = preflight.replace('/usr/bin/python3 -I /usr/lib/steamos-nvidia/driver-change.py', command)
            for integration, size, free, success in ((1, 5, 5, False), (1, 5, 6, True),
                                                     (1, 8, 9, False), (1, 8, 10, True),
                                                     (0, 5, 8, False), (0, 5, 9, True),
                                                     (0, 8, 9, False), (0, 8, 10, True)):
                with self.subTest(size=size, free=free):
                    result = shell('set -eu; target_dev=test; '
                                   'blockdev() { echo ' + str(size * 1024**3) + '; }; '
                                   'export TEST_INTEGRATION=' + str(integration) + '; '
                                   'export TEST_FREE_BYTES=' + str(free * 1024**3) + '\n' + preflight)
                    self.assertEqual(result.returncode == 0, success, result.stderr)

    def test_mode_requires_a_valid_transaction_before_checking_space(self):
        with patch.object(m, 'request_config', side_effect=ValueError('changed transaction')), patch.object(m, 'check_home_space') as check:
            with self.assertRaisesRegex(ValueError, 'changed transaction'):
                m.check_staging_space(str(5 * 1024**3))
            check.assert_not_called()

    def test_build_phase_rechecks_free_space_against_its_own_capacity(self):
        with patch.object(m.shutil, 'disk_usage') as usage:
            usage.return_value.free = 9 * 1024**3 - 1
            with self.assertRaisesRegex(ValueError, 'driver rebuild'):
                m.build_workspace_size()
            usage.return_value.free += 1
            self.assertEqual(m.build_workspace_size(), 8 * 1024**3)


class OrphanBuildFiles(unittest.TestCase):
    def test_only_unowned_exact_files_are_allowed(self):
        from test_pc_support import shell
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'usr/bin').mkdir(parents=True)
            for name in ('owned', 'orphan'):
                (root / 'usr/bin' / name).touch()
            archive = root / 'tools.pkg.tar.zst'
            archive.touch()
            result = shell("""source lib/pc-support.sh
pacman() { printf '%s\\n' / /usr/bin/owned /usr/bin/orphan /usr/bin/absent; }
chroot() { [[ ${*: -1} == /usr/bin/owned ]]; }
pc_build_overwrites "$1" "$2"
""", str(root), str(archive))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, 'usr/bin/orphan')

    def test_archive_read_failure_is_not_ignored(self):
        from test_pc_support import shell
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / 'bad.pkg.tar.zst'
            archive.touch()
            result = shell('source lib/pc-support.sh; pacman() { return 1; }; pc_build_overwrites "$1" "$2"', tmp, str(archive))
            self.assertNotEqual(result.returncode, 0)

class ObsoleteDriverFiles(unittest.TestCase):
    def test_removes_only_old_manifest_files(self):
        from test_pc_support import shell
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / 'usr/lib/holo/pacmandb/local/nvidia-utils-1.0-1'
            db.mkdir(parents=True)
            lib = root / 'usr/lib'
            for name in ('old.so', 'keep.so', 'unrelated.so'):
                (lib / name).touch()
            (db / 'files').write_text('%FILES%\nusr/lib/\nusr/lib/old.so\nusr/lib/keep.so\n')
            wanted = root / 'wanted'
            wanted.write_text('usr/lib/keep.so\n')
            result = shell('source lib/pc-support.sh; pc_remove_obsolete_driver_files "$1" "$2"', tmp, str(wanted))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse((lib / 'old.so').exists())
            self.assertTrue((lib / 'keep.so').exists())
            self.assertTrue((lib / 'unrelated.so').exists())

    def test_rejects_escape_before_removing_anything(self):
        from test_pc_support import shell
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / 'usr/lib/holo/pacmandb/local/nvidia-utils-1.0-1'
            db.mkdir(parents=True)
            old = root / 'usr/lib/old.so'
            old.touch()
            (db / 'files').write_text('%FILES%\nusr/lib/old.so\n../../outside\n')
            wanted = root / 'wanted'
            wanted.touch()
            result = shell('source lib/pc-support.sh; pc_remove_obsolete_driver_files "$1" "$2"', tmp, str(wanted))
            self.assertNotEqual(result.returncode, 0)
            self.assertTrue(old.exists())

if __name__ == '__main__':
    unittest.main()
