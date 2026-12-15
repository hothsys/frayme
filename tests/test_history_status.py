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
  interrupted: { dir: "/v", scanned: 3, total: 10, status: "interrupted",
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
  { ts: 1500, dir: "/a/b", status: "interrupted" },
  { ts: 1000, dir: "/a/b" },
], 3000);
results.dropdown = elements["prev-scans-select"].children.map((o) => o.textContent);
console.log(JSON.stringify(results));
"""


SAVE_HARNESS = r"""
const fs = require("fs");
const vm = require("vm");

function element() {
  return {
    style: {}, textContent: "", value: "", title: "", innerHTML: "",
    disabled: false, selected: false, children: [],
    classList: { toggle() {}, add() {}, remove() {} },
    appendChild(child) { this.children.push(child); },
    insertAdjacentHTML() {},
    querySelector() { return element(); },
  };
}
const elements = {};
const puts = [];
let deferOpen = false;
const pendingOpens = [];
function fakeReq(result) {
  const req = {};
  queueMicrotask(() => req.onsuccess && req.onsuccess({ target: { result } }));
  return req;
}
const store = {
  put(record, ts) { puts.push(JSON.parse(JSON.stringify(record))); return fakeReq(ts); },
  getAllKeys() { return fakeReq(puts.map((r) => r.ts)); },
  getAll() { return fakeReq(puts.slice()); },
  delete() {},
};
const db = { transaction: () => ({ objectStore: () => store }) };
let source = null;
const sandbox = {
  console, setTimeout, clearTimeout,
  folderData: {}, recoveredFiles: {}, eventSource: null, currentFilter: "all",
  alert() {},
  EventSource: class { constructor() { source = this; } close() {} },
  CSS: { escape: (v) => v },
  indexedDB: {
    open() {
      const req = {};
      if (deferOpen) pendingOpens.push(req);
      else queueMicrotask(() => req.onsuccess({ target: { result: db } }));
      return req;
    },
  },
  document: {
    body: element(),
    getElementById(id) {
      if (!elements[id]) elements[id] = element();
      return elements[id];
    },
    createElement() { return element(); },
    querySelectorAll() { return []; },
  },
  buildIssueRowHtml() { return ""; },
  appendIssueRow() {},
};
vm.createContext(sandbox);
for (const f of process.argv.slice(1)) {
  vm.runInContext(fs.readFileSync(f, "utf8"), sandbox);
}
const tick = () => new Promise((r) => setTimeout(r, 10));

(async () => {
  const results = {};
  // Actual disconnect path: findings present, no server complete event.
  elements["dir-input"] = element();
  elements["dir-input"].value = "/videos";
  sandbox.startScan();
  sandbox.folderData["/videos"] = {
    issues: [{ filename: "a.mov", status: "corrupt" }], total: 1,
  };
  elements["p-total"].textContent = "10";
  elements["p-scanned"].textContent = "3";
  elements["p-issues"].textContent = "1";
  source.onerror();
  await tick();
  results.disconnect = {
    notice: elements["scan-notice"].textContent,
    saved: puts[puts.length - 1],
  };

  // Deferred IndexedDB open: mutate everything saveScan used to read
  // after the await, simulating another scan or restore in the wait.
  elements["dir-input"].value = "/first";
  elements["s-scanned"].textContent = "3";
  sandbox.folderData = {
    "/first": { issues: [{ filename: "a.mov", status: "corrupt" }], total: 1 },
  };
  deferOpen = true;
  const saving = sandbox.saveScan("interrupted", 10);
  elements["dir-input"].value = "/second";
  elements["s-scanned"].textContent = "9";
  delete sandbox.folderData["/first"];
  sandbox.folderData["/second"] = {
    issues: [{ filename: "b.mov", status: "empty" }], total: 1,
  };
  deferOpen = false;
  pendingOpens.splice(0).forEach((req) =>
    req.onsuccess({ target: { result: db } }));
  await saving;
  await tick();
  results.deferred = puts[puts.length - 1];
  console.log(JSON.stringify(results));
})();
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
        self.assertEqual(results["interrupted"]["display"], "block")
        self.assertIn("interrupted after 3 of 10", results["interrupted"]["text"])
        self.assertIn("Completion is unknown", results["interrupted"]["text"])
        self.assertTrue(results["dropdown"][2].endswith("· partial"))
        self.assertTrue(results["dropdown"][3].endswith("· status unknown"))

    def test_disconnect_saves_interrupted_and_save_snapshots_first(self):
        out = subprocess.run(
            [
                "node",
                "-e",
                SAVE_HARNESS,
                str(ROOT / "js" / "history.js"),
                str(ROOT / "js" / "scan.js"),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        results = json.loads(out.stdout)
        saved = results["disconnect"]["saved"]
        self.assertEqual(saved["status"], "interrupted")
        self.assertEqual(saved["dir"], "/videos")
        self.assertEqual(saved["scanned"], 3)
        self.assertEqual(saved["total"], 10)
        self.assertEqual(saved["folderData"]["/videos"]["issues"][0]["filename"], "a.mov")
        self.assertIn("interrupted after 3 of 10", results["disconnect"]["notice"])
        self.assertIn("Completion is unknown", results["disconnect"]["notice"])

        deferred = results["deferred"]
        self.assertEqual(deferred["status"], "interrupted")
        self.assertEqual(deferred["dir"], "/first")
        self.assertEqual(deferred["scanned"], 3)
        self.assertEqual(deferred["total"], 10)
        self.assertEqual(list(deferred["folderData"]), ["/first"])
        self.assertEqual(deferred["folderData"]["/first"]["issues"][0]["filename"], "a.mov")


if __name__ == "__main__":
    unittest.main()
