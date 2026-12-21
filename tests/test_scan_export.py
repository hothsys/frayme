"""Saved scan exports stay tied to the accepted displayed snapshot."""

import shutil
import subprocess
import unittest
import urllib.error
from pathlib import Path

from tests.test_server import ServerTestCase

ROOT = Path(__file__).resolve().parents[1]


class ExportSnapshots(ServerTestCase):
    def test_saved_exports_are_independent_and_never_fall_back(self):
        a, first = self.post("/api/load-scan", {"results": [{"filename": "first.mp4"}]})
        b, second = self.post("/api/load-scan", {"results": [{"filename": "second.mp4"}]})
        self.assertEqual((a, b), (200, 200))
        self.assertNotEqual(first["scan_id"], second["scan_id"])
        for snapshot, expected, absent in (
            (first, b"first.mp4", b"second.mp4"),
            (second, b"second.mp4", b"first.mp4"),
        ):
            status, _, data = self.get(f"/api/export?scan={snapshot['scan_id']}")
            self.assertEqual(status, 200)
            self.assertIn(expected, data)
            self.assertNotIn(absent, data)
        for missing in ("missing-id", ""):
            with self.assertRaises(urllib.error.HTTPError) as failed:
                self.get(f"/api/export?scan={missing}")
            self.assertEqual(failed.exception.code, 404)
            failed.exception.close()


HARNESS = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const events = [];
const elements = {};
const requests = [];
const downloads = [];
const sandbox = {
  console, currentSort: '', folderData: {}, window: {location: {}},
  setTimeout() {}, URL: {createObjectURL(blob) { return blob; }},
  document: {
    getElementById(id) { return elements[id] ||= {style: {}, disabled: false}; },
    createElement() { return {click() { downloads.push(this.href); }}; },
  },
  watchMount() {}, upsertFolderGroup() {}, appendIssueRow() {}, updateSummary() {}, applyFilter() {},
  fetch(path, options) {
    if (options) return new Promise((resolve, reject) => requests.push({path, options, resolve, reject}));
    events.push(path);
    return Promise.resolve({ok: true, blob: async () => path});
  },
};
vm.createContext(sandbox);
for (const path of process.argv.slice(1)) vm.runInContext(fs.readFileSync(path, 'utf8'), sandbox);
Object.assign(sandbox, {upsertFolderGroup() {}, appendIssueRow() {}, updateSummary() {}, applyFilter() {}});
const scan = (ts) => ({dir: `/${ts}`, status: 'completed', folderData: {[ts]: {issues: [{filename: `${ts}.mp4`}], total: 1}}});
const flush = () => new Promise((resolve) => setImmediate(resolve));
const ok = (id) => ({ok: true, json: async () => ({scan_id: id})});
(async () => {
  sandbox.loadScan = async (ts) => scan(ts);
  const a = sandbox.loadSelectedScan({value: 1});
  await flush();
  assert.equal(elements['export-csv'].disabled, true);
  await sandbox.exportData('csv');
  assert.deepEqual(events, []);
  const b = sandbox.loadSelectedScan({value: 2});
  await flush();
  requests[1].resolve(ok('snapshot-2'));
  await b;
  requests[0].resolve(ok('snapshot-1'));
  await a;
  assert.equal(elements['export-csv'].disabled, false);
  assert.equal(elements['dir-input'].value, '/2');
  await sandbox.exportData('csv');
  assert.deepEqual(downloads, ['/api/export?format=csv&scan=snapshot-2']);
  assert.equal(JSON.parse(requests[1].options.body).results[0].filename, '2.mp4');

  const c = sandbox.loadSelectedScan({value: 3});
  await flush();
  requests[2].resolve({ok: false});
  await c;
  assert.match(elements['export-status'].textContent, /Could not prepare CSV/);
  assert.equal(elements['export-csv'].disabled, true);
  await sandbox.exportData('csv');
  assert.equal(events.length, 1);
  assert.equal(sandbox.window.location.href, undefined);

  let finishSlowLoad;
  sandbox.loadScan = (ts) => ts === 4 ? new Promise((resolve) => { finishSlowLoad = resolve; }) : Promise.resolve(scan(ts));
  const d = sandbox.loadSelectedScan({value: 4});
  const e = sandbox.loadSelectedScan({value: 5});
  await flush();
  requests[3].resolve(ok('snapshot-5'));
  await e;
  finishSlowLoad(scan(4));
  await d;
  assert.equal(requests.length, 4);
  assert.equal(elements['dir-input'].value, '/5');
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""


@unittest.skipUnless(shutil.which("node"), "JavaScript test requires Node.js")
class DisplayedScanExport(unittest.TestCase):
    def test_delayed_rejected_and_quickly_switched_scans(self):
        check = subprocess.run(
            ["node", "-e", HARNESS, str(ROOT / "js/scan.js"), str(ROOT / "js/history.js")],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(check.returncode, 0, check.stderr)
