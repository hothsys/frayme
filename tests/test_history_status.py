"""Saved-scan completion status survives reopening (#97)."""

import json
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

HARNESS = r"""
const fs = require("fs");
const vm = require("vm");

function element() {
  return {
    style: {},
    textContent: "",
    value: "",
    title: "",
    innerHTML: "",
    disabled: false,
    selected: false,
    children: [],
    appendChild(child) { this.children.push(child); },
  };
}

const elements = {};
const sandbox = {
  console,
  folderData: {},
  document: {
    getElementById(id) {
      if (!elements[id]) elements[id] = element();
      return elements[id];
    },
    createElement() { return element(); },
  },
  upsertFolderGroup() {},
  appendIssueRow() {},
  updateSummary() {},
  applyFilter() {},
};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(process.argv[1], "utf8"), sandbox);

const results = {};
for (const [name, saved] of Object.entries({
  cancelled: { dir: "/v", scanned: 3, total: 10, status: "cancelled",
               folderData: { "/v": { issues: [], total: 1 } } },
  completed: { dir: "/v", scanned: 10, total: 10, status: "completed",
               folderData: { "/v": { issues: [], total: 1 } } },
  legacy: { dir: "/v", scanned: 3,
            folderData: { "/v": { issues: [], total: 1 } } },
})) {
  elements["scan-notice"] = element();
  sandbox.folderData = {};
  sandbox.restoreScan(saved);
  results[name] = {
    display: elements["scan-notice"].style.display || "",
    text: elements["scan-notice"].textContent,
  };
}

sandbox.populateScanDropdown([
  { ts: 3000, dir: "/a/b", status: "cancelled" },
  { ts: 2000, dir: "/a/b", status: "completed" },
  { ts: 1000, dir: "/a/b" },
], 3000);
results.dropdown = elements["prev-scans-select"].children.map((o) => o.textContent);
console.log(JSON.stringify(results));
"""


@unittest.skipUnless(shutil.which("node"), "node not available")
class HistoryStatusTest(unittest.TestCase):
    def test_restore_and_dropdown_markers(self):
        out = subprocess.run(
            ["node", "-e", HARNESS, str(ROOT / "js" / "history.js")],
            capture_output=True,
            text=True,
            check=True,
        )
        results = json.loads(out.stdout)
        self.assertEqual(results["cancelled"]["display"], "block")
        self.assertIn("cancelled after 3 of 10", results["cancelled"]["text"])
        self.assertIn("partial", results["cancelled"]["text"])
        self.assertNotEqual(results["completed"]["display"], "block")
        self.assertEqual(results["legacy"]["display"], "block")
        self.assertIn("no completion status", results["legacy"]["text"])
        self.assertTrue(results["dropdown"][0].endswith("· partial"))
        self.assertNotIn("partial", results["dropdown"][1])
        self.assertTrue(results["dropdown"][2].endswith("· status unknown"))


if __name__ == "__main__":
    unittest.main()
