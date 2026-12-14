"""The build artifact must ship every file the launchers delegate to.

frayme.sh and Frayme.command both exec server.sh, so an artifact without
it cannot start Frayme at all (#94).
"""

import os
import stat
import unittest

from tests.fixtures import PROJECT_DIR


def artifact_paths():
    """The artifact-path list from .github/workflows/build.yml."""
    workflow = os.path.join(PROJECT_DIR, ".github", "workflows", "build.yml")
    with open(workflow) as f:
        lines = f.read().splitlines()
    paths = []
    in_block = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("artifact-path:"):
            in_block = True
            continue
        if in_block:
            # Block entries are indented deeper than the artifact-path key;
            # the next key at or above that indent ends the list.
            if stripped and not line.startswith("        "):
                break
            if stripped:
                paths.append(stripped)
    return paths


class BuildArtifact(unittest.TestCase):
    def test_artifact_includes_executable_server_sh(self):
        paths = artifact_paths()
        # A reformatted workflow must fail loudly, not pass on an empty list.
        self.assertTrue(paths, "parsed artifact-path list is empty")
        self.assertIn("server.sh", paths)
        mode = os.stat(os.path.join(PROJECT_DIR, "server.sh")).st_mode
        self.assertTrue(mode & stat.S_IXUSR, "server.sh is not executable")


if __name__ == "__main__":
    unittest.main()
