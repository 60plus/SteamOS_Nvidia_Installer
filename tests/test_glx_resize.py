"""Exercise the GLX ownership policy without an X server."""
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


class ResizeTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("cc"), "C compiler required")
    def test_cross_connection_and_repeat_binding(self):
        source = Path(__file__).parent / "native-compositor" / "resize-policy.c"
        with tempfile.TemporaryDirectory() as work:
            exe = Path(work) / "resize-policy"
            subprocess.run(["cc", "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror",
                            str(source), "-o", str(exe)], check=True)
            subprocess.run([str(exe)], check=True)
