import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
INSTALLER = (ROOT/'steamos-nvidia-installer.sh').read_text()
STARTUP = INSTALLER.split('# ---------------------------------------------------------------- helpers', 1)[0]


class BuildPermissions(unittest.TestCase):
    def test_private_caller_umask_does_not_hide_installer_from_users(self):
        for mask in ('0077', '0027'):
            with self.subTest(mask=mask), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                root.chmod(0o755)
                (root/'etc').mkdir(mode=0o755)
                (root/'etc/os-release').write_text('NAME=SteamOS\n')
                command = 'umask '+mask+'\n'+STARTUP+r"""
source lib/pc-support.sh
pc_write_runtime_info "$1" test-kernel test-driver "" 0
"""
                result = subprocess.run(['bash', '-c', command, 'permissions-test', str(root)],
                                        cwd=ROOT, capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr)
                destination = root/'usr/lib/steamos-nvidia'
                script = destination/'install-target.py'
                shutil.copyfile(ROOT/'scripts/install-target.py', script)
                script.chmod(0o755)
                if os.geteuid() == 0:
                    # Use a different unprivileged account so a root-only check
                    # cannot accidentally accept an inaccessible image path.
                    result = subprocess.run(['python3', '-I', str(script), '--help'],
                        capture_output=True, text=True, timeout=15,
                        user=65534, group=65534, extra_groups=[])
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn('usage:', result.stdout)
                for directory in (root/'usr', root/'usr/lib', destination):
                    self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o755)
                self.assertEqual(stat.S_IMODE((destination/'runtime-info.txt').stat().st_mode), 0o644)


if __name__ == '__main__':
    unittest.main()
