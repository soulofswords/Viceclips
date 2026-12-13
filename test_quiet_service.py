import os
import subprocess
import sys
import unittest
from pathlib import Path


@unittest.skipUnless(os.name == 'nt', 'Windows service')
class QuietServiceTest(unittest.TestCase):
    def test_pythonw_helpers_are_windowless(self):
        # Isolate the service's subprocess policy from the test runner.
        script = """
import autoshorts as app
import subprocess as sp
import sys
app.quiet_windows_children()
probe = 'import ctypes; print(int(bool(ctypes.windll.kernel32.GetConsoleWindow())))'
out = sp.check_output([sys.executable.replace("pythonw.exe", "python.exe"), "-c", probe],
                      creationflags=sp.CREATE_NEW_PROCESS_GROUP)
assert out.strip() == b"0", out
assert sp.check_output(["cmd.exe", "/d", "/c", "echo ok"]).strip() == b"ok"
for name in ["ffmpeg", "ffprobe"]:
    assert sp.run([name, "-version"], capture_output=True, check=True).stdout.startswith(name.encode())
print("ok")
"""
        result = subprocess.run([Path(sys.executable).with_name("pythonw.exe"), "-c", script],
                                capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), b"ok")


if __name__ == "__main__":
    unittest.main()
