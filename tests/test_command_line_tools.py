"""The missing-Command-Line-Tools path of ./server.sh, with stubbed macOS commands."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

FUNCTION = (ROOT / "server.sh").read_text().split('APPLE_PYTHON="${', 1)[1]
FUNCTION = 'APPLE_PYTHON="${' + FUNCTION.split("Command Line Tools installed.", 1)[0]
FUNCTION += 'Command Line Tools installed."\n}\n'


def run(tmp_path, xcode_select, pgrep="exit 1", **env):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stubs = {"uname": "echo Darwin", "python3": ":", "xcode-select": xcode_select, "pgrep": pgrep}
    for name, body in stubs.items():
        path = bin_dir / name
        path.write_text(f"#!/bin/bash\n{body}\n")
        path.chmod(0o755)
    return subprocess.run(
        [
            shutil.which("bash"),
            "-c",
            "set -euo pipefail\n" + FUNCTION + "ensure_command_line_tools",
        ],
        env={
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "STATE": str(tmp_path),
            "APPLE_PYTHON": str(bin_dir / "python3"),
            "CLT_POLL_SECONDS": "0",
            "HOME": os.environ.get("HOME", "/tmp"),
            **env,
        },
        capture_output=True,
        text=True,
        timeout=30,
    )


# Tools appear on the third check, after --install was asked for.
APPEARS = """[[ "$1" == --install ]] && { echo yes > "$STATE/installs"; exit 0; }
echo . >> "$STATE/polls"
(( $(wc -l < "$STATE/polls") > 2 ))"""
ABSENT = '[[ "$1" == --install ]] && exit 0; exit 1'


class CommandLineToolsTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name)

    def test_tools_present_no_installer(self):
        result = run(self.tmp, "exit 0")
        self.assertEqual((result.returncode, result.stdout), (0, ""))

    def test_installs_waits_and_continues(self):
        result = run(self.tmp, APPEARS)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.tmp / "installs").exists())
        self.assertIn("Command Line Tools installed.", result.stdout)

    def test_installer_that_cannot_start(self):
        result = run(self.tmp, "exit 1")
        self.assertEqual(result.returncode, 1)
        self.assertIn("did not start", result.stderr)

    def test_cancelled_install(self):
        pgrep = 'echo . >> "$STATE/seen"; (( $(wc -l < "$STATE/seen") < 2 ))'
        result = run(self.tmp, ABSENT, pgrep)
        self.assertEqual(result.returncode, 1)
        self.assertIn("closed before it finished", result.stderr)

    def test_wait_has_a_limit(self):
        result = run(self.tmp, ABSENT, CLT_WAIT_SECONDS="0")
        self.assertEqual(result.returncode, 1)
        self.assertIn("Gave up waiting", result.stderr)


if __name__ == "__main__":
    unittest.main()
