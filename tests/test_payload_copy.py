"""Regression tests for package lists, using real rsync on disposable trees."""
from pathlib import Path
import shutil
import tempfile
import unittest

from test_pc_support import INSTALLER, REPATCH, shell


@unittest.skipUnless(shutil.which('rsync'), 'rsync is required for payload copy tests')
class PayloadCopy(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / 'source'
        self.target = self.root / 'target'
        self.target.mkdir()
        self.inventory = self.root / 'files.txt'
        self.entries = ['/', '/usr/', '/usr/bin/', '/usr/lib/', '/usr/lib32/']
        self.kept = {'usr/bin/nvidia-smi', 'usr/share/licenses/nvidia/test LICENSE'}
        self.trimmed = {'usr/bin/nvidia-cuda-mps-control', 'etc/OpenCL/vendors/nvidia.icd'}
        for directory in ('usr/lib', 'usr/lib32'):
            for library in ('libcuda', 'libnvidia-encode', 'libnvcuvid',
                            'libnvidia-ptxjitcompiler', 'libnvidia-gpucomp'):
                versioned = f'{directory}/{library}.so.620.73.04'
                self.kept.add(versioned)
                self.add_file(versioned)
                for suffix, link in (('.so.1', library + '.so.620.73.04'), ('.so', library + '.so.1')):
                    name = directory + '/' + library + suffix
                    self.kept.add(name)
                    (self.source / name).symlink_to(link)
            for library in ('libcudadebugger', 'libnvidia-nvvm', 'libnvidia-opencl', 'libnvoptix', 'libOpenCL'):
                versioned = f'{directory}/{library}.so.620.73.04'
                self.trimmed.add(versioned)
                self.add_file(versioned)
                name = f'{directory}/{library}.so.1'
                self.trimmed.add(name)
                (self.source / name).symlink_to(library + '.so.620.73.04')
        for name in sorted(self.kept | self.trimmed):
            if not (self.source / name).exists():
                self.add_file(name)
            self.entries.append('/' + name)
        (self.source / 'usr/bin/nvidia-smi').chmod(0o755)
        for name in ('usr/bin/gcc', 'usr/bin/make', 'usr/bin/dkms',
                     'usr/lib/unrelated.so', 'usr/lib32/unrelated.so', 'usr/lib/build/nested'):
            self.add_file(name)
        # Duplicate package entries and directory symlinks must not expand.
        self.entries += ['/usr/bin/nvidia-smi', '/usr/share/data-link']
        (self.source / 'usr/share/data-link').symlink_to('../lib/build')
        self.kept.add('usr/share/data-link')
        self.inventory.write_text('\n'.join(self.entries) + '\n')

    def add_file(self, name):
        path = self.source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(('contents: ' + name).encode())

    def copy(self, trim, script):
        # Execute the actual list preparation used by each production caller.
        line = next(line for line in script.splitlines() if line.startswith('pc_payload_filelist '))
        return shell('''set -eu
source lib/pc-support.sh
FILELIST="$1/files.txt"; WORK="$1"; TRIM_CUDA="$2"
die() { echo "$*" >&2; exit 1; }
''' + line + '''
list="$FILELIST.rel"; [[ -f "$list" ]] || list="$WORK/files.rel"
rsync -a --files-from="$list" "$1/source/" "$1/target/"
''', str(self.root), str(trim))

    def assert_copied(self, expected):
        actual = {str(p.relative_to(self.target)) for p in self.target.rglob('*')
                  if p.is_file() or p.is_symlink()}
        self.assertEqual(actual, expected)
        for name in expected:
            original, copied = self.source / name, self.target / name
            if original.is_symlink():
                self.assertTrue(copied.is_symlink(), name)
                self.assertEqual(copied.readlink(), original.readlink(), name)
            else:
                self.assertEqual(copied.read_bytes(), original.read_bytes(), name)
                self.assertEqual(copied.stat().st_mode, original.stat().st_mode, name)

    def test_image_copy_trims_optional_compute_without_extra_files(self):
        result = self.copy(1, INSTALLER)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_copied(self.kept)

    def test_repatch_copy_keeps_streaming_symlinks_and_no_build_tools(self):
        result = self.copy(1, REPATCH)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_copied(self.kept)

    def test_untrimmed_copy_still_excludes_unlisted_files(self):
        result = self.copy(0, INSTALLER)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_copied(self.kept | self.trimmed)

    def test_all_trimmed_or_directory_entries_produce_an_empty_copy(self):
        self.inventory.write_text('/\n/usr/\n/usr/lib/\n/usr/lib/libnvoptix.so.1\n')
        result = self.copy(1, REPATCH)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_copied(set())

    def test_invalid_path_stops_before_any_copy(self):
        for name in ('../../outside', '/usr/../outside', '//usr/bin/gcc', './usr/bin/gcc'):
            with self.subTest(name=name):
                self.inventory.write_text('/usr/bin/nvidia-smi\n' + name + '\n')
                result = self.copy(1, REPATCH)
                self.assertNotEqual(result.returncode, 0)
                self.assert_copied(set())


if __name__ == '__main__':
    unittest.main()
