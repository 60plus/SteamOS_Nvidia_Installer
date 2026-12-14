import fcntl
import json
import os
import subprocess
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
BODY = (ROOT/'lib/pc-support.sh').read_text().split("<<'WORK_IMAGE_CLEANUP'\n", 1)[1].split('\nWORK_IMAGE_CLEANUP\n', 1)[0]
scope = {'__name__': 'workspace_cleanup_test'}
exec(compile(BODY, 'workspace-cleanup', 'exec'), scope)


@unittest.skipUnless(os.geteuid() == 0, 'root-owned workspace safety checks')
class WorkspaceCleanup(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)

    def file(self, name):
        path = self.directory/name; path.write_bytes(b'workspace')
        return path

    def clean(self, kind='driver-root', used=None):
        return scope['clean'](self.directory, kind, used or set())

    def test_only_matching_unused_root_owned_regular_files_are_removed(self):
        old = self.file('.steamos-driver-root.Abc123.img')
        other = self.file('.steamos-nvidia-work.Abc123.img')
        unrelated = self.file('games.img')
        user = self.file('.steamos-driver-root.User12.img'); os.chown(user, 1234, 1234)
        self.assertEqual(self.clean(), [old.name])
        for path in (other, unrelated, user): self.assertTrue(path.exists())
        self.assertEqual(self.clean('repatch'), [other.name])

    def test_symlinks_hardlinks_and_locked_images_are_not_deleted(self):
        target = self.file('keep.img')
        symlink = self.directory/'.steamos-driver-root.Link12.img'; symlink.symlink_to(target)
        hardlink = self.directory/'.steamos-driver-root.Hard12.img'; os.link(target, hardlink)
        locked = self.file('.steamos-driver-root.Lock12.img')
        with locked.open('rb') as fd:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self.clean(), [])
        self.assertTrue(symlink.is_symlink())
        for path in (target, hardlink, locked): self.assertTrue(path.exists())

    def test_loop_device_inode_is_protected_even_when_backing_path_changes(self):
        path = self.file('.steamos-driver-root.Loop12.img'); info = path.stat()
        output = json.dumps({'loopdevices': [{'back-maj:min': f'{os.major(info.st_dev)}:{os.minor(info.st_dev)}',
                                               'back-ino': info.st_ino}]})
        with patch.object(scope['subprocess'], 'check_output', return_value=output):
            used = scope['in_use']()
        self.assertEqual(self.clean(used=used), [])
        self.assertTrue(path.exists())

    def test_open_file_descriptor_is_protected_without_a_loop_device(self):
        path = self.file('.steamos-driver-root.Open12.img')
        with path.open('rb'):
            with patch.object(scope['subprocess'], 'check_output', return_value='{"loopdevices": []}'):
                used = scope['in_use']()
            self.assertEqual(self.clean(used=used), [])
        self.assertTrue(path.exists())

    def test_writable_parent_is_not_swept(self):
        path = self.file('.steamos-driver-root.Risk12.img')
        self.directory.chmod(0o777)
        with self.assertRaises(ValueError): self.clean()
        self.assertTrue(path.exists())

    def test_unreadable_loop_metadata_does_not_mean_no_active_loops(self):
        with patch.object(scope['subprocess'], 'check_output', return_value='{}'):
            with self.assertRaises(KeyError): scope['in_use']()


class CleanupLocks(unittest.TestCase):
    def test_desktop_cleanup_skips_a_running_repatch_and_reclaims_it_when_idle(self):
        from test_driver_change import m
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp); support = root/'support.sh'; lockfile = root/'repatch.lock'
            support.write_text('pc_cleanup_work_images() { printf "%s\\n" "$1"; }\n')
            calls = []
            def run(*args, **kwargs):
                script = args[2].replace('/usr/lib/steamos-nvidia/pc-support.sh', str(support))
                script = script.replace('/run/steamos-nvidia-repatch.lock', str(lockfile))
                value = subprocess.run(['bash', '-c', script], capture_output=True, text=True, check=True)
                calls.append(value.stdout.splitlines())
            with lockfile.open('w') as lock, patch.object(m, 'run', side_effect=run):
                fcntl.flock(lock, fcntl.LOCK_EX)
                m.cleanup_update_workspaces()
                self.assertEqual(calls[-1], ['driver-root'])
                fcntl.flock(lock, fcntl.LOCK_UN)
                m.cleanup_update_workspaces()
                self.assertEqual(calls[-1], ['driver-root', 'repatch'])
