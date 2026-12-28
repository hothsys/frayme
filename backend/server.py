"""HTTP server: serves the web app and routes /api requests."""

import contextlib
import csv
import io
import json
import logging
import os
import subprocess
import sys
import time
from collections import OrderedDict
from http.server import SimpleHTTPRequestHandler
from threading import Lock
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

from .config import DEFAULT_OUTPUT_DIR, VIDEO_EXTS
from .detect import check_video
from .donors import _ensure_donor_pool, _usable_donor
from .findings import describe_contents_cached
from .jobs import cancel_job, clear_finished, enqueue_job, list_jobs, rotate_output
from .recovery import _check_output_dir, _execute_recovery
from .scan import scan_directory_gen
from .state import APP_DIR, donor_lock, donor_map, donor_pool, scan_state
from .tools import _ffmpeg_path, _ffprobe_path, has_ffmpeg, has_ffprobe

# Caps on JSON request bodies, in bytes. A larger Content-Length claim is
# refused with 413 instead of being read. /api/load-scan carries a whole scan
# result set, so it gets more headroom: at roughly 1 KB per issue entry
# (filepath, status, reason, details), 64 MB covers tens of thousands of
# damaged files from one scan.
MAX_JSON_BODY = 1_048_576
MAX_LOAD_SCAN_BODY = 64 * 1024 * 1024
# Store the CSV itself, not mutable scan results. Bound retention for repeated
# selections and concurrent clients; a missing ID never falls back to another scan.
_export_snapshots = OrderedDict()
_export_lock = Lock()

# The mount-status stream polls the folder every fifth of this interval
# (3 seconds) and writes a heartbeat comment once per interval (15 seconds),
# so a client that has gone away surfaces as a failed write and the handler
# thread exits instead of polling forever. Tests patch it down.
MOUNT_HEARTBEAT_SECONDS = 15

# ─── HTTP handler ─────────────────────────────────────────────────────────────


class FrameHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=APP_DIR, **kwargs)

    def end_headers(self):
        # Make browsers revalidate static assets so CSS/JS edits show up on reload
        if not self._route_path().startswith("/api/"):
            self.send_header("Cache-Control", "no-cache")
        # From here the status line is on the wire, so do_GET's error guard
        # must not write a second response (see below).
        self._headers_sent = True
        super().end_headers()

    def _allowed_hosts(self):
        # Built at request time from the actual bind port, so the guard and
        # the UI stay in sync whatever port the server was started on.
        port = self.server.server_address[1]
        return {f"localhost:{port}", f"127.0.0.1:{port}", f"[::1]:{port}"}

    def _allowed_origins(self):
        return {f"http://{h}" for h in self._allowed_hosts()}

    def _check_host(self):
        # A foreign Host means DNS rebinding or a cross-site request, not
        # the local UI, so it is rejected on every route.
        host = self.headers.get("Host", "")
        if host in self._allowed_hosts():
            return True
        logging.getLogger("frayme.http").warning(
            "%s %s: rejected, unexpected Host %r",
            self.command,
            self._route_path(),
            host,
        )
        return False

    def _check_origin(self):
        # Browsers always send Origin on POST; a missing one is a local
        # non-browser client, which is not the UI either.
        origin = self.headers.get("Origin")
        if origin is not None and origin in self._allowed_origins():
            return True
        logging.getLogger("frayme.http").warning(
            "%s %s: rejected, unexpected Origin %r",
            self.command,
            self._route_path(),
            origin,
        )
        return False

    def _check_fetch_site(self):
        # Another site can send a GET here with a good Host (an image or an
        # EventSource). Browsers label those requests, so refuse them; clients
        # that send no label are not web pages.
        site = self.headers.get("Sec-Fetch-Site")
        if site in (None, "same-origin", "none"):
            return True
        logging.getLogger("frayme.http").warning(
            "%s %s: rejected, %s request",
            self.command,
            self._route_path(),
            site,
        )
        return False

    def _reject_forbidden(self):
        if self._route_path().startswith("/api/"):
            self._send_json({"error": "Forbidden"}, 403)
        else:
            self.send_error(403)

    def _send_json(self, data, status=200):
        body = json.dumps(data, default=str).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self, max_bytes=MAX_JSON_BODY):
        """Parsed JSON body, or {} for an empty one. A missing Content-Length
        reads as 0 (js/scan.js posts /api/cancel with no body). A malformed or
        negative value gets a 400, and a claim over max_bytes gets a 413 with
        the connection closed, without reading the body. Both error cases send
        the response here and return None, so the caller stops."""
        raw = self.headers.get("Content-Length")
        if raw is None:
            return {}
        try:
            length = int(raw)
        except ValueError:
            self._send_json({"error": "Invalid Content-Length"}, 400)
            return None
        if length < 0:
            self._send_json({"error": "Invalid Content-Length"}, 400)
            return None
        if length > max_bytes:
            self.close_connection = True
            self._send_json({"error": "Request body too large"}, 413)
            return None
        if length == 0:
            return {}
        try:
            return json.loads(self.rfile.read(length))
        except (json.JSONDecodeError, ValueError):
            return {}

    def _query_params(self):
        return parse_qs(urlparse(self.path).query)

    def _route_path(self):
        return urlparse(self.path).path

    # ── GET routes ──

    def do_GET(self):
        # Per request, not per connection: a kept-alive connection reuses
        # this handler, and a previous response must not suppress the 500.
        self._headers_sent = False
        path = ""
        try:
            path = self._route_path()
            if not self._check_host():
                return self._reject_forbidden()
            if path.startswith("/api/") and not self._check_fetch_site():
                return self._reject_forbidden()
            if path == "/api/scan":
                self._handle_scan()
            elif path == "/api/export":
                self._handle_export()
            elif path == "/api/browse":
                self._handle_browse()
            elif path == "/api/status":
                self._handle_status()
            elif path == "/api/recover-status":
                self._handle_recover_status()
            elif path == "/api/mount-status":
                self._handle_mount_status()
            else:
                super().do_GET()
        except (ConnectionResetError, BrokenPipeError):
            pass
        except Exception:
            # Same guard as do_POST: a raised handler still gets a response
            # instead of dropping the connection. The client gets a fixed
            # message; details go to the log only, so internals never leak.
            # A streaming handler (scan, mount-status) that already sent its
            # headers cannot be answered again, so it is logged and closed.
            logging.getLogger("frayme.http").exception("unhandled error in do_GET %s", path)
            if self._headers_sent:
                self.close_connection = True
            else:
                # Discard any status line buffered by a handler that raised
                # between send_response and end_headers, so the 500 is the
                # only response on the wire.
                self._headers_buffer = []
                with contextlib.suppress(Exception):
                    self._send_json({"error": "internal error"}, 500)

    # ── POST routes ──

    def do_POST(self):
        path = self._route_path()
        try:
            if not self._check_host():
                return self._reject_forbidden()
            if not self._check_origin():
                return self._reject_forbidden()
            if path == "/api/cancel":
                self._handle_cancel()
            elif path == "/api/reveal":
                self._handle_reveal()
            elif path == "/api/set-donor":
                self._handle_set_donor()
            elif path == "/api/recover":
                self._handle_recover()
            elif path == "/api/recover-queue":
                self._handle_recover_queue()
            elif path == "/api/recover-queue-clear":
                self._handle_recover_queue_clear()
            elif path == "/api/recover-cancel":
                self._handle_recover_cancel()
            elif path == "/api/rotate-output":
                self._handle_rotate_output()
            elif path == "/api/load-scan":
                self._handle_load_scan()
            elif path == "/api/add-donor-folder":
                self._handle_add_donor_folder()
            elif path == "/api/file-details":
                self._handle_file_details()
            else:
                self.send_error(404)
        except (ConnectionResetError, BrokenPipeError):
            pass
        except Exception:
            # A raised handler still gets a response instead of dropping the
            # connection (same guard as docucloak#22). The client gets a fixed
            # message; details go to the log only, so internals never leak.
            logging.getLogger("frayme.http").exception("unhandled error in do_POST %s", self.path)
            with contextlib.suppress(Exception):
                self._send_json({"error": "internal error"}, 500)

    # ── Handler methods ──

    def _handle_scan(self):
        params = self._query_params()
        root_dir = params.get("dir", [""])[0].strip()
        if not root_dir:
            return self._send_json({"error": "No directory specified"}, 400)

        # A new id makes any still-running previous scan stop on its own
        scan_state["scan_id"] += 1
        scan_id = scan_state["scan_id"]
        scan_state["cancelled"] = False
        scan_state["running"] = True
        scan_state["results"] = []
        with donor_lock:
            donor_pool.clear()

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        try:
            for event in scan_directory_gen(root_dir, scan_id):
                if event.get("type") == "issue":
                    scan_state["results"].append(event)
                line = f"data: {json.dumps(event, default=str)}\n\n"
                self.wfile.write(line.encode())
                self.wfile.flush()
        except (ConnectionResetError, BrokenPipeError):
            pass
        finally:
            if scan_state["scan_id"] == scan_id:
                scan_state["running"] = False

    def _handle_cancel(self):
        scan_state["cancelled"] = True
        self._send_json({"ok": True})

    def _handle_export(self):
        params = parse_qs(urlparse(self.path).query, keep_blank_values=True)
        if "scan" in params:
            scan_id = params["scan"][0]
            with _export_lock:
                body = _export_snapshots.get(scan_id)
            if body is None:
                return self._send_json({"error": "Reopen this scan before exporting."}, 404)
        else:
            body = self._scan_csv(scan_state.get("results", []))
        self.send_response(200)
        self.send_header("Content-Type", "text/csv")
        self.send_header("Content-Disposition", "attachment; filename=video_scan_results.csv")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    @staticmethod
    def _scan_csv(results):
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(
            [
                "Status",
                "Filename",
                "Extension",
                "Directory",
                "Full Path",
                "File Size (bytes)",
                "Issue",
                "Found",
                "Notes",
            ]
        )
        for r in results:
            findings = (r.get("details") or {}).get("findings") or {}
            writer.writerow(
                [
                    r.get("status", ""),
                    r.get("filename", ""),
                    r.get("ext", ""),
                    r.get("dir", ""),
                    r.get("filepath", ""),
                    r.get("file_size", ""),
                    r.get("reason", ""),
                    " · ".join(findings.get("facts", [])),
                    " | ".join(n.get("text", "") for n in findings.get("notes", [])),
                ]
            )

        return output.getvalue().encode()

    def _handle_browse(self):
        params = self._query_params()
        path = params.get("path", [""])[0].strip()
        if not path:
            if sys.platform == "darwin":
                path = "/Volumes"
            else:
                path = "/"

        if not os.path.isdir(path):
            return self._send_json({"error": "Not a directory", "path": path}, 400)

        entries = []
        try:
            for name in sorted(os.listdir(path)):
                if name.startswith("."):
                    continue
                full = os.path.join(path, name)
                if os.path.isdir(full):
                    entries.append({"name": name, "path": full})
        except PermissionError:
            return self._send_json({"error": "Permission denied", "path": path}, 403)

        self._send_json({"path": path, "entries": entries})

    def _handle_mount_status(self):
        params = self._query_params()
        path = params.get("path", [""])[0].strip()
        if not path:
            return self._send_json({"error": "No path specified"}, 400)

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        last_exists = None
        loops = 0
        try:
            while True:
                try:
                    exists = os.path.isdir(path) and next(os.scandir(path), None) is not None
                except OSError:
                    exists = False
                if exists != last_exists:
                    last_exists = exists
                    event = json.dumps({"exists": exists, "path": path})
                    self.wfile.write(f"data: {event}\n\n".encode())
                    self.wfile.flush()
                loops += 1
                if loops % 5 == 0:
                    # Heartbeat comment: ignored by EventSource, but the
                    # write fails once the client is gone, ending the thread.
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                time.sleep(MOUNT_HEARTBEAT_SECONDS / 5)
        except OSError:
            # ConnectionResetError and BrokenPipeError, plus the plain
            # OSError a half-closed socket raises on some platforms.
            pass

    def _handle_status(self):
        self._send_json(
            {
                "ffmpeg": has_ffmpeg(),
                "ffprobe": has_ffprobe(),
                "ffmpeg_path": _ffmpeg_path or "",
                "ffprobe_path": _ffprobe_path or "",
                "default_output_dir": DEFAULT_OUTPUT_DIR,
            }
        )

    def _handle_reveal(self):
        data = self._read_json_body()
        if data is None:
            return
        filepath = data.get("filepath", "")
        if not filepath or not os.path.exists(filepath):
            return self._send_json({"error": "File not found"}, 404)

        # On a Mac, opening a .app folder would launch it: select it instead.
        if sys.platform == "darwin" and any(
            part.lower().endswith(".app") for part in os.path.realpath(filepath).split(os.sep)
        ):
            data["open"] = False

        # open: show a folder's contents instead of selecting it in its parent
        if data.get("open") and os.path.isdir(filepath):
            opener = {"darwin": "open", "win32": "explorer"}.get(sys.platform, "xdg-open")
            try:
                subprocess.Popen([opener, filepath])
            except Exception as e:
                return self._send_json({"error": str(e)}, 500)
            return self._send_json({"ok": True})

        try:
            if sys.platform == "darwin":
                subprocess.Popen(["open", "-R", filepath])
            elif sys.platform == "win32":
                subprocess.Popen(["explorer", "/select,", filepath])
            else:
                dirpath = os.path.dirname(filepath)
                subprocess.Popen(["xdg-open", dirpath])
        except Exception as e:
            return self._send_json({"error": str(e)}, 500)

        self._send_json({"ok": True})

    def _handle_load_scan(self):
        # Give each restored scan a separate export snapshot. Keep the
        # active results update for the existing recovery and details tools.
        if scan_state.get("running"):
            return self._send_json({"error": "A scan is running"}, 409)
        data = self._read_json_body(MAX_LOAD_SCAN_BODY)
        if data is None:
            return
        results = data.get("results")
        if not isinstance(results, list):
            return self._send_json({"error": "No results provided"}, 400)
        csv_body = self._scan_csv(results)
        if len(csv_body) > MAX_LOAD_SCAN_BODY:
            return self._send_json({"error": "This scan is too large to export."}, 413)
        scan_id = uuid4().hex
        with _export_lock:
            retained = sum(map(len, _export_snapshots.values()))
            while len(_export_snapshots) >= 4 or retained + len(csv_body) > MAX_LOAD_SCAN_BODY:
                _, removed = _export_snapshots.popitem(last=False)
                retained -= len(removed)
            _export_snapshots[scan_id] = csv_body
        scan_state["results"] = results
        self._send_json({"ok": True, "count": len(results), "scan_id": scan_id})

    def _handle_file_details(self):
        # The slow part of a damaged file's description (a scan of all its
        # media data), run when the user opens the row's details
        data = self._read_json_body()
        if data is None:
            return
        filepath = data.get("filepath", "")
        if (
            not filepath
            or not os.path.isfile(filepath)
            or os.path.splitext(filepath)[1].lower() not in VIDEO_EXTS - {".avi"}
        ):
            return self._send_json({"error": "File not found"}, 404)
        details = next(
            (
                r.get("details")
                for r in scan_state.get("results", [])
                if r.get("filepath") == filepath
            ),
            None,
        )
        try:
            notes = describe_contents_cached(filepath, details)
        except Exception as e:
            return self._send_json({"error": f"Could not read the file: {e}"}, 500)
        self._send_json({"ok": True, "notes": notes})

    def _handle_add_donor_folder(self):
        # The user points at a folder of healthy videos from the same camera;
        # they become donor candidates for the damaged file's folder, and SPS
        # probing picks the one that matches
        data = self._read_json_body()
        if data is None:
            return
        filepath = data.get("filepath", "")
        donor_dir = os.path.expanduser(data.get("donor_dir", "").strip())
        if not filepath or not os.path.isdir(donor_dir):
            return self._send_json({"error": "Folder not found"}, 404)
        found, checked = [], 0
        deadline = time.time() + 60
        for dirpath, dirnames, filenames in os.walk(donor_dir):
            dirnames[:] = [d for d in dirnames if not d.startswith(".") and d != "__MACOSX"]
            for name in sorted(filenames):
                fpath = os.path.join(dirpath, name)
                if os.path.splitext(name)[1].lower() not in VIDEO_EXTS or fpath == filepath:
                    continue
                checked += 1
                try:
                    status, _, details = check_video(fpath)
                except Exception:
                    continue
                if _usable_donor(status, details):
                    found.append(fpath)
            if checked >= 2000 or time.time() > deadline:
                break
        fdir = os.path.dirname(filepath)
        _ensure_donor_pool(fdir)
        with donor_lock:
            pool = donor_pool.setdefault(fdir, [])
            added = [f for f in found if f not in pool]
            pool[:0] = added
        self._send_json({"ok": True, "added": len(added), "found": len(found), "checked": checked})

    def _handle_set_donor(self):
        data = self._read_json_body()
        if data is None:
            return
        filepath = data.get("filepath", "")
        if not filepath or not os.path.exists(filepath):
            return self._send_json({"error": "File not found"}, 404)

        directory = data.get("directory", os.path.dirname(filepath))
        donor_map[directory] = filepath
        self._send_json({"ok": True, "directory": directory, "donor": os.path.basename(filepath)})

    def _handle_recover(self):
        data = self._read_json_body()
        if data is None:
            return
        filepath = data.get("filepath", "")
        donor_override = data.get("donor", "")

        if not filepath or not os.path.exists(filepath):
            return self._send_json({"error": "File not found"}, 404)
        output_dir, error = _check_output_dir(data.get("output_dir", ""))
        if error:
            return self._send_json({"error": error}, 400)

        try:
            resp = _execute_recovery(filepath, donor_override, output_dir)
            self._send_json(resp)
        except ValueError as e:
            self._send_json({"error": str(e)}, 422)
        except Exception as e:
            self._send_json({"error": f"Recovery failed: {e}"}, 500)

    def _handle_recover_queue(self):
        data = self._read_json_body()
        if data is None:
            return
        code, payload = enqueue_job(
            data.get("filepath", ""),
            data.get("donor", ""),
            data.get("output_dir", ""),
            data.get("rotation"),
        )
        self._send_json(payload, code)

    def _handle_recover_status(self):
        self._send_json({"jobs": list_jobs()})

    def _handle_rotate_output(self):
        data = self._read_json_body()
        if data is None:
            return
        code, payload = rotate_output(data.get("output", ""), data.get("rotation"))
        self._send_json(payload, code)

    def _handle_recover_cancel(self):
        data = self._read_json_body()
        if data is None:
            return
        job_id = str(data.get("job_id", ""))
        code, payload = cancel_job(job_id)
        self._send_json(payload, code)

    def _handle_recover_queue_clear(self):
        self._send_json({"ok": True, "cleared": clear_finished()})

    def log_message(self, format, *args):
        # Request lines go to the log file, not stderr. Only the method and
        # the path are logged, never the query string or user text in it.
        logging.getLogger("frayme.http").info("%s %s", self.command, urlparse(self.path).path)

    def log_error(self, format, *args):
        # BaseHTTPRequestHandler routes errors through log_message by
        # default, which would log the request line a second time. Log the
        # error itself instead, at error level.
        logging.getLogger("frayme.http").error(format % args)
