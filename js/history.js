// Previous scans: saved results kept in the browser (IndexedDB).

// ── Previous scans (IndexedDB) ──

// Generic rather than the app's name, so renaming the app doesn't strand
// saved scans in a database the page no longer opens
const DB_NAME = "scan-history";
const DB_STORE = "scan";
const MAX_SCANS = 10;

function openDB() {
  return new Promise((resolve, reject) => {
    const req = indexedDB.open(DB_NAME, 1);
    req.onupgradeneeded = (e) => e.target.result.createObjectStore(DB_STORE);
    req.onsuccess = (e) => resolve(e.target.result);
    req.onerror = (e) => reject(e.target.error);
  });
}

function idbReq(req) {
  return new Promise((resolve, reject) => {
    req.onsuccess = (e) => resolve(e.target.result);
    req.onerror = (e) => reject(e.target.error);
  });
}

async function saveScan(status, total) {
  // Snapshot the whole record before any await: another scan or restore
  // during the IndexedDB open must not pair this status and total with
  // that scan's directory, counts, or rows. Only an explicit completion
  // asserts "completed"; an unspecified status stays unknown.
  const ts = Date.now();
  const record = {
    ts,
    dir: document.getElementById("dir-input").value.trim(),
    folderData: JSON.parse(JSON.stringify(folderData)),
    scanned:
      parseInt(String(document.getElementById("s-scanned").textContent).replace(/,/g, ""), 10) || 0,
    status: status || "interrupted",
    skipped: skippedFolders.slice(),
  };
  if (total != null) record.total = total;
  try {
    const db = await openDB();
    const tx1 = db.transaction(DB_STORE, "readwrite");
    await idbReq(tx1.objectStore(DB_STORE).put(record, ts));

    // Prune oldest beyond MAX_SCANS
    const tx2 = db.transaction(DB_STORE, "readwrite");
    const store = tx2.objectStore(DB_STORE);
    const keys = (await idbReq(store.getAllKeys())).sort((a, b) => a - b);
    while (keys.length > MAX_SCANS) store.delete(keys.shift());

    const scans = await loadSavedScans();
    populateScanDropdown(scans, ts);
  } catch {}
}

async function loadSavedScans() {
  try {
    const db = await openDB();
    const all = await idbReq(db.transaction(DB_STORE, "readonly").objectStore(DB_STORE).getAll());
    return all.sort((a, b) => b.ts - a.ts);
  } catch {
    return [];
  }
}

async function loadScan(ts) {
  try {
    const db = await openDB();
    return await idbReq(db.transaction(DB_STORE, "readonly").objectStore(DB_STORE).get(ts));
  } catch {
    return null;
  }
}

async function clearAllScans() {
  resetScanExport();
  try {
    const db = await openDB();
    await idbReq(db.transaction(DB_STORE, "readwrite").objectStore(DB_STORE).clear());
  } catch {}
  document.getElementById("prev-scans-row").style.display = "none";
  Object.keys(folderData).forEach((k) => {
    delete folderData[k];
  });
  document.getElementById("folder-list").innerHTML = "";
  hideScanResults();
}

async function loadSelectedScan(sel) {
  const ts = parseInt(sel.value, 10);
  if (!ts) return;
  const selection = beginSavedScanExport();
  const saved = await loadScan(ts);
  if (selection !== savedScanExport) return;
  if (!saved) {
    document.getElementById("export-status").textContent =
      "Could not load this saved scan for export.";
    alert("Could not load this scan. It may have been cleared. Try rescanning.");
    return;
  }
  Object.keys(folderData).forEach((k) => {
    delete folderData[k];
  });
  document.getElementById("folder-list").innerHTML = "";
  hideScanResults();
  restoreScan(saved);
  watchMount(saved.dir);

  // The server accepts an immutable snapshot, not the shared current scan.
  const results = [].concat(...Object.values(saved.folderData).map((fd) => fd.issues));
  await acceptSavedScanExport(selection, results);
}

function populateScanDropdown(scans, selectTs) {
  const row = document.getElementById("prev-scans-row");
  const sel = document.getElementById("prev-scans-select");
  if (!scans || scans.length === 0) {
    row.style.display = "none";
    return;
  }

  // Exact date and time in the user's locale, e.g. "Oct 26, 2026, 2:15 PM"
  const when = (ts) =>
    new Date(ts).toLocaleString(undefined, {
      year: "numeric",
      month: "short",
      day: "numeric",
      hour: "numeric",
      minute: "2-digit",
    });
  sel.innerHTML = "";
  if (!selectTs) {
    const placeholder = document.createElement("option");
    placeholder.value = "";
    placeholder.textContent = "Select a scan to load…";
    placeholder.disabled = placeholder.selected = true;
    sel.appendChild(placeholder);
  }
  [...scans]
    .sort((a, b) => b.ts - a.ts)
    .forEach((scan) => {
      // most recent first
      const opt = document.createElement("option");
      opt.value = scan.ts;
      const parts = (scan.dir || "").split("/").filter(Boolean);
      const short = parts.length > 2 ? `…/${parts.slice(-2).join("/")}` : scan.dir || "";
      const marker =
        scan.status === "cancelled" || scan.status === "interrupted"
          ? " · partial"
          : scan.status === "completed"
            ? ""
            : " · status unknown";
      opt.textContent = when(scan.ts) + (short ? ` · ${short}` : "") + marker;
      opt.title = scan.dir || "";
      sel.appendChild(opt);
    });
  if (selectTs) sel.value = selectTs;
  row.style.display = "flex";
}

function restoreScan(saved) {
  Object.assign(folderData, saved.folderData);
  if (saved.dir) document.getElementById("dir-input").value = saved.dir;

  document.getElementById("results-section").style.display = "block";
  for (const [dir, fd] of Object.entries(folderData)) {
    upsertFolderGroup(dir);
    for (const ev of fd.issues) appendIssueRow(dir, ev);
  }

  const notice = document.getElementById("scan-notice");
  if (saved.status === "cancelled") {
    notice.style.display = "block";
    notice.textContent =
      saved.total != null
        ? `Scan cancelled after ${saved.scanned || 0} of ${saved.total} files. Results are partial.`
        : `Scan cancelled after ${saved.scanned || 0} files checked. Results are partial.`;
  } else if (saved.status === "interrupted") {
    notice.style.display = "block";
    notice.textContent =
      saved.total != null
        ? `Scan interrupted after ${saved.scanned || 0} of ${saved.total} files. Completion is unknown, so results may be partial.`
        : `Scan interrupted after ${saved.scanned || 0} files checked. Completion is unknown, so results may be partial.`;
  } else if (saved.status !== "completed") {
    notice.style.display = "block";
    notice.textContent = "This saved scan has no completion status, so it may be partial.";
  }

  const skipped = saved.skipped || [];
  if (skipped.length) {
    notice.textContent =
      notice.style.display === "block"
        ? `${notice.textContent} ${skippedNotice(skipped)}`
        : skippedNotice(skipped);
    notice.style.display = "block";
  }

  const total = Object.values(folderData).reduce((s, f) => s + f.total, 0);
  updateSummary(total, saved.scanned || 0);
  document.getElementById("export-bar").style.display = "flex";

  applyFilter();
}
