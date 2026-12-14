"""Exercise fixture setup, stopping before its first disk-tool invocation."""
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


class FixtureSetup(unittest.TestCase):
    def test_real_build_inputs_are_present_before_any_image_is_created(self):
        class StopBeforeDiskTools(Exception):
            pass
        with tempfile.TemporaryDirectory() as temp:
            with patch.object(sys, 'argv', ['complete_build_fixture.py', temp]), \
                 patch.object(subprocess, 'run', side_effect=StopBeforeDiskTools) as command:
                with self.assertRaises(StopBeforeDiskTools):
                    runpy.run_path(str(ROOT/'tests/integration/complete_build_fixture.py'))
            self.assertEqual(command.call_args.args[0][0], 'truncate')
            repo = next(Path(temp).glob('complete-test-*'))/'repo'
            for name in ('tools/build-complete.sh', 'tools/check-build-host.sh',
                         'tools/prepare-build-root.sh', 'config/build-baselines.json'):
                self.assertEqual((repo/name).read_bytes(), (ROOT/name).read_bytes(), name)


if __name__ == '__main__':
    unittest.main()
