"""Execute the real launcher with a shared home and no host integration /usr.

This is a path/container regression check, not a GPU rendering benchmark.
"""
import importlib.util
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

SOURCE = Path(__file__).parents[1]
spec = importlib.util.spec_from_file_location('runtime_manager', SOURCE / 'scripts/native-compositor.py')
manager = importlib.util.module_from_spec(spec)
spec.loader.exec_module(manager)

@unittest.skipUnless(os.geteuid() == 0 and shutil.which('chroot') and shutil.which('ldd'),
                     'requires an isolated Linux root test environment')
class SharedHomeStartup(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        bash = Path(shutil.which('bash'))
        libraries = re.findall(r'(/[^\s()]+)', subprocess.check_output(['ldd', str(bash)], text=True))
        for path in [str(bash), *libraries]:
            src = Path(path)
            if not src.is_file():
                continue
            target = self.root / str(src).lstrip('/')
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, target)
            target.chmod(0o755)
        (self.root / 'bin').mkdir(exist_ok=True)
        if not (self.root / 'bin/bash').exists():
            shutil.copyfile(bash, self.root / 'bin/bash')
            (self.root / 'bin/bash').chmod(0o755)
        self.home = self.root / 'home/deck'
        self.steam = self.home / '.local/share/Steam/steamrt64'
        self.steam.mkdir(parents=True)
        runtime = self.home / '.local/share/steamos-nvidia/gpu'
        runtime.mkdir(parents=True)
        shutil.copyfile(SOURCE / 'scripts/gpu-helper.sh', runtime / 'launch')
        (runtime / 'launch').chmod(0o755)
        # A valid loadable library is enough for this launcher-path check.
        libc = next(Path(p) for p in libraries if Path(p).name == 'libc.so.6')
        shutil.copyfile(libc, runtime / 'steamwebhelper-nv-tfp-vk.so')
        (runtime / 'nvtfp-helper').write_text('#!/bin/bash\nexit 0\n')
        (runtime / 'nvtfp-helper').chmod(0o755)
        (self.steam / 'steamwebhelper').write_text(
            '#!/bin/bash\nprintf "preload=%s\\nhelper=%s\\n" "${LD_PRELOAD-}" "${NVTFP_HELPER-}"\n'
            'printf "arg=%s\\n" "$@"\n')
        (self.steam / 'steamwebhelper').chmod(0o755)
        self.wrapper = self.steam / 'steamwebhelper.sh'
        self.wrapper.write_bytes(manager.wrapper_bytes())
        self.wrapper.chmod(0o755)
        self.assertFalse((self.root / 'usr/lib/steamos-nvidia').exists())

    def launch(self, *args, session='1'):
        env = dict(os.environ, HOME='/home/deck', STEAMOS_NVIDIA_GPU_SESSION=session)
        for key in ('LD_PRELOAD', 'LD_LIBRARY_PATH', 'NVTFP_HELPER', 'NVTFP_SAVED_PRELOAD'):
            env.pop(key, None)
        return subprocess.run(['chroot', str(self.root), '/bin/bash',
                               '/home/deck/.local/share/Steam/steamrt64/steamwebhelper.sh', *args],
                              env=env, capture_output=True, text=True)

    def test_released_wrapper_fails_but_home_wrapper_starts(self):
        self.wrapper.write_bytes(b'#!/bin/bash\nexec /usr/lib/steamos-nvidia/gpu-helper.sh "$@"\n')
        failed = self.launch()
        self.assertEqual(failed.returncode, 127)
        self.assertIn('No such file', failed.stderr)
        self.wrapper.write_bytes(manager.wrapper_bytes())
        fixed = self.launch('argument with spaces')
        self.assertEqual(fixed.returncode, 0, fixed.stderr)
        self.assertIn('preload=/home/deck/.local/share/steamos-nvidia/gpu/steamwebhelper-nv-tfp-vk.so', fixed.stdout)
        self.assertIn('helper=/home/deck/.local/share/steamos-nvidia/gpu/nvtfp-helper', fixed.stdout)
        self.assertIn('arg=argument with spaces', fixed.stdout)
        self.assertEqual(fixed.stderr, '')

    def test_desktop_start_does_not_inject_gpu(self):
        result = self.launch(session='0')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('preload=\nhelper=\n', result.stdout)

    def test_child_process_does_not_inject_gpu(self):
        result = self.launch('--type=renderer')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('preload=\nhelper=\n', result.stdout)

if __name__ == '__main__':
    unittest.main(verbosity=2)
