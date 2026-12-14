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
        shutil.copyfile(SOURCE / 'scripts/gpu-helper.sh', runtime / 'webhelper-env.bash')
        self.key = '0123456789abcdef' * 2
        active = self.home / '.local/state/steamos-nvidia/native-compositor/active-launch'
        active.parent.mkdir(parents=True)
        active.write_text(self.key + '\n')
        # The unmodified vendor script uses dirname on the stock path.
        shutil.copyfile(shutil.which('dirname'), self.root / 'bin/dirname')
        (self.root / 'bin/dirname').chmod(0o755)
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
        self.wrapper.write_bytes(manager.ORIGINAL_WRAPPER)
        self.wrapper.chmod(0o755)
        self.assertFalse((self.root / 'usr/lib/steamos-nvidia').exists())

    def launch(self, *args, session='1'):
        env = dict(os.environ, HOME='/home/deck', STEAMOS_NVIDIA_GPU_SESSION=session,
                   STEAMOS_NVIDIA_GPU_LAUNCH=self.key,
                   BASH_ENV='/home/deck/.local/share/steamos-nvidia/gpu/webhelper-env.bash')
        for key in ('LD_PRELOAD', 'LD_LIBRARY_PATH', 'NVTFP_HELPER', 'NVTFP_SAVED_PRELOAD'):
            env.pop(key, None)
        return subprocess.run(['chroot', str(self.root), '/bin/bash',
                               '/home/deck/.local/share/Steam/steamrt64/steamwebhelper.sh', *args],
                              env=env, capture_output=True, text=True)

    def launch_gpu(self, reject='', devkit=False):
        """Run the actual session launcher inside the isolated fixture root."""
        scripts = {
            'usr/bin/python3': '#!/bin/bash\n[[ "${3-}" == "${TEST_REJECT-}" ]] && exit 1\nexit 0\n',
            'usr/bin/steam': '#!/bin/bash\nprintf "route=steam\\nsession=%s\\n" "${STEAMOS_NVIDIA_GPU_SESSION-}"\nprintf "arg=%s\\n" "$@"\n',
            'usr/lib/steamos/steam-launcher': '#!/bin/bash\nprintf "route=vendor\\nsession=%s\\n" "${STEAMOS_NVIDIA_GPU_SESSION-}"\nprintf "arg=%s\\n" "$@"\n',
        }
        if devkit:
            scripts['home/deck/devkit-game/devkit-steam'] = scripts['usr/bin/steam'].replace('route=steam', 'route=devkit')
        for name, body in scripts.items():
            target = self.root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(body)
            target.chmod(0o755)
        launcher = self.root / 'usr/lib/steamos-nvidia/gpu-launcher.sh'
        launcher.parent.mkdir(parents=True, exist_ok=True)
        launcher.write_bytes((SOURCE / 'scripts/gpu-launcher.sh').read_bytes())
        env = dict(os.environ, HOME='/home/deck', TEST_REJECT=reject)
        for key in ('LD_PRELOAD', 'LD_LIBRARY_PATH', 'STEAMOS_NVIDIA_GPU_SESSION'):
            env.pop(key, None)
        return subprocess.run(['chroot', str(self.root), '/bin/bash',
                               '/usr/lib/steamos-nvidia/gpu-launcher.sh'],
                              env=env, capture_output=True, text=True)

    def test_session_launcher_passes_both_cef_flags_to_steam_and_devkit(self):
        expected = ['-steamos3', '-steampal', '-steamdeck', '-gamepadui',
                    '-cef-force-gpu', '-cef-disable-xcomposite-workaround']
        for devkit in (False, True):
            with self.subTest(devkit=devkit):
                result = self.launch_gpu(devkit=devkit)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('route=' + ('devkit' if devkit else 'steam'), result.stdout)
                self.assertIn('session=1', result.stdout)
                self.assertEqual([s[4:] for s in result.stdout.splitlines() if s.startswith('arg=')], expected)

    def test_session_launcher_keeps_disabled_or_failed_preparation_on_vendor_path(self):
        for rejected in ('enabled', 'prepare-launch'):
            with self.subTest(rejected=rejected):
                result = self.launch_gpu(reject=rejected)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('route=vendor\nsession=\n', result.stdout)
                self.assertNotIn('-cef-', result.stdout)
                self.assertNotIn('session=1', result.stdout)

    def test_legacy_host_path_fails_but_unmodified_vendor_script_starts(self):
        self.wrapper.write_bytes(b'#!/bin/bash\nexec /usr/lib/steamos-nvidia/gpu-helper.sh "$@"\n')
        failed = self.launch()
        self.assertEqual(failed.returncode, 127)
        self.assertIn('No such file', failed.stderr)
        self.wrapper.write_bytes(manager.ORIGINAL_WRAPPER)
        fixed = self.launch('argument with spaces')
        self.assertEqual(self.wrapper.read_bytes(), manager.ORIGINAL_WRAPPER)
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

    def test_game_script_clears_selector_before_starting_another_shell(self):
        game = self.home / 'start game.sh'
        game.write_text(
            '#!/bin/bash\nset -eu\n'
            '[[ ! -v BASH_ENV && ! -v STEAMOS_NVIDIA_GPU_SESSION && ! -v STEAMOS_NVIDIA_GPU_LAUNCH ]]\n'
            'unset SteamAppId SteamGameId STEAM_COMPAT_APP_ID\n'
            'exec /bin/bash "$HOME/.local/share/Steam/steamrt64/steamwebhelper.sh" "$@"\n')
        for key in ('SteamAppId', 'SteamGameId', 'STEAM_COMPAT_APP_ID'):
            with self.subTest(marker=key):
                env = {'HOME': '/home/deck', 'PATH': '/bin', key: '100',
                       'STEAMOS_NVIDIA_GPU_SESSION': '1', 'STEAMOS_NVIDIA_GPU_LAUNCH': self.key,
                       'BASH_ENV': '/home/deck/.local/share/steamos-nvidia/gpu/webhelper-env.bash'}
                result = subprocess.run(
                    [shutil.which('chroot'), str(self.root), '/bin/bash', '/home/deck/start game.sh', 'a b'],
                    env=env, capture_output=True, text=True, timeout=5)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, 'preload=\nhelper=\narg=a b\n')

    def test_no_preload_for_unknown_script_of_the_expected_size(self):
        edited = manager.ORIGINAL_WRAPPER.replace(b'set -eu', b'set -e ')
        self.assertNotEqual(edited, manager.ORIGINAL_WRAPPER)
        self.wrapper.write_bytes(edited)
        result = self.launch()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('preload=\nhelper=\n', result.stdout)
        self.assertEqual(self.wrapper.read_bytes(), edited)

    def test_revoked_launch_keeps_original_browser(self):
        (self.home / '.local/state/steamos-nvidia/native-compositor/active-launch').unlink()
        result = self.launch()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('preload=\nhelper=\n', result.stdout)
        self.assertEqual(self.wrapper.read_bytes(), manager.ORIGINAL_WRAPPER)

if __name__ == '__main__':
    unittest.main(verbosity=2)
