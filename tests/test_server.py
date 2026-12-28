"""The HTTP layer: static files, JSON endpoints, and the event streams.

Starts the real server on a free port.
"""

import http.client
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

from backend import jobs
from backend import server as server_module
from backend.server import MAX_JSON_BODY, MAX_LOAD_SCAN_BODY, FrameHandler
from tests.fixtures import CLIPS, PROJECT_DIR, FrayTestCase, drop_moov, needs_ffmpeg, needs_x264


class ServerTestCase(FrayTestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), FrameHandler)
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def get(self, path):
        with urllib.request.urlopen(self.base + path, timeout=120) as r:
            return r.status, r.headers, r.read()

    def post(self, path, data):
        # The UI posts from its own page, so the request carries the
        # same-origin Origin header the guard requires.
        req = urllib.request.Request(
            self.base + path,
            data=json.dumps(data).encode(),
            headers={
                "Content-Type": "application/json",
                "Origin": self.base,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            body = e.read()
            try:
                return e.code, json.loads(body)
            except ValueError:
                return e.code, {}  # an HTML error page

    def events(self, path):
        """Server-sent events up to the final one. The stream's connection
        stays open afterwards (the page's EventSource closes it)."""
        events = []
        with urllib.request.urlopen(self.base + path, timeout=120) as r:
            self.assertEqual(r.headers["Content-Type"], "text/event-stream")
            for line in r:
                if line.startswith(b"data: "):
                    events.append(json.loads(line[6:]))
                    if events[-1]["type"] in ("complete", "cancelled", "error"):
                        break
        return events


class StaticFiles(ServerTestCase):
    def test_page_and_every_asset_it_links(self):
        status, headers, body = self.get("/")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Cache-Control"], "no-cache")
        html = body.decode()
        assets = re.findall(r'(?:src|href)="(/[^"]+)"', html)
        self.assertTrue(any(a.startswith("/js/") for a in assets))
        for asset in assets:
            with self.subTest(asset=asset):
                status, _, data = self.get(asset)
                self.assertEqual(status, 200)
                self.assertTrue(data)

    def test_scripts_listed_in_index_exist_and_main_is_last(self):
        with open(os.path.join(PROJECT_DIR, "index.html")) as f:
            scripts = re.findall(r'<script src="/js/([^"]+)"', f.read())
        self.assertEqual(scripts[-1], "main.js")
        on_disk = sorted(
            n for n in os.listdir(os.path.join(PROJECT_DIR, "js")) if n.endswith(".js")
        )
        self.assertEqual(sorted(scripts), on_disk, "index.html and js/ disagree")


class Endpoints(ServerTestCase):
    def tearDown(self):
        jobs.clear_finished()
        super().tearDown()

    def test_status(self):
        status, _, body = self.get("/api/status")
        data = json.loads(body)
        self.assertEqual(status, 200)
        self.assertIn("ffmpeg", data)
        self.assertIn("default_output_dir", data)

    def test_browse(self):
        _, _, body = self.get("/api/browse?path=" + urllib.request.quote(self.work))
        names = [e["name"] for e in json.loads(body)["entries"]]
        self.assertIn("videos", names)
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.get("/api/browse?path=" + urllib.request.quote(self.work + "/nope"))
        self.assertEqual(ctx.exception.code, 400)

    def test_queue_rejects_bad_requests(self):
        self.assertEqual(self.post("/api/recover-queue", {"filepath": "/nope.mp4"})[0], 404)
        path = self.damaged("x.mp4")
        open(path, "wb").close()
        code, data = self.post(
            "/api/recover-queue", {"filepath": path, "output_dir": os.path.join(self.work, "nope")}
        )
        self.assertEqual((code, data.get("error_kind")), (400, "output_dir"))
        self.assertEqual(self.post("/api/recover-cancel", {"job_id": "nope"})[0], 409)
        self.assertEqual(self.post("/api/unknown", {})[0], 404)

    @needs_ffmpeg
    @needs_x264
    def test_scan_stream_then_recover(self):
        self.place(CLIPS.get("donor", pattern="b"), "donor.mp4")
        damaged = drop_moov(CLIPS.get("base"), self.damaged("clip.mp4"))
        events = self.events("/api/scan?dir=" + urllib.request.quote(self.src_dir))
        self.assertEqual(events[-1]["type"], "complete")
        issues = [e for e in events if e["type"] == "issue"]
        self.assertEqual([e["filepath"] for e in issues], [damaged])

        code, data = self.post(
            "/api/recover-queue", {"filepath": damaged, "output_dir": self.out_dir}
        )
        self.assertEqual(code, 200, data)
        from tests.test_queue_and_scan import wait_for

        job = wait_for(data["job_id"])
        self.assertEqual(job["status"], "done", job.get("error"))
        self.assertEqual(job["result"]["donor_used"], "donor.mp4")
        # The size comparison uses the scan's record of the damaged file
        self.assertIsNotNone(job["result"]["recovery_pct"])

        self.assertIn("copied from the donor", " ".join(n["text"] for n in job["result"]["notes"]))

        _, _, body = self.get("/api/recover-status")
        self.assertIn(data["job_id"], [j["id"] for j in json.loads(body)["jobs"]])
        _, _headers, body = self.get("/api/export")
        csv_text = body.decode()
        self.assertIn("clip.mp4", csv_text)
        self.assertIn("Found,Notes", csv_text.splitlines()[0])
        self.assertIn("No orientation", csv_text)

        # The full look at a file, run when its notes are opened
        code, data = self.post("/api/file-details", {"filepath": damaged})
        self.assertEqual(code, 200, data)
        self.assertIn("Video fills", data["notes"][0]["text"])
        self.assertEqual(self.post("/api/file-details", {"filepath": "/nope.mp4"})[0], 404)


class GetErrorGuard(ServerTestCase):
    """frayme#96: an unexpected error in a GET handler gets the same fixed
    500 JSON as do_POST, unless a streaming response has already started."""

    def raw_get(self, path):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=20)
        try:
            conn.request("GET", path)
            resp = conn.getresponse()
            return resp.status, resp.headers, resp.read()
        finally:
            conn.close()

    def test_browse_listing_failure_is_500_json(self):
        # A folder that disappears between the isdir check and the listing
        # raises an OSError _handle_browse does not catch.
        path = "/api/browse?path=" + urllib.request.quote(self.work)
        with mock.patch.object(
            server_module.os, "listdir", side_effect=OSError("injected listing failure")
        ), self.assertLogs("frayme.http", level="ERROR") as logs:
            status, headers, body = self.raw_get(path)
        self.assertEqual(status, 500)
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertEqual(json.loads(body), {"error": "internal error"})
        self.assertNotIn(b"injected listing failure", body)
        self.assertTrue(any("/api/browse" in line for line in logs.output), logs.output)

    def test_streaming_failure_after_headers_sends_no_second_response(self):
        # The scan stream sends its headers before iterating, so a failure
        # there can only be logged and closed, never answered with a 500.
        path = "/api/scan?dir=" + urllib.request.quote(self.work)
        with mock.patch.object(
            server_module,
            "scan_directory_gen",
            side_effect=OSError("injected scan failure"),
        ), self.assertLogs("frayme.http", level="ERROR") as logs:
            status, headers, body = self.raw_get(path)
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "text/event-stream")
        self.assertNotIn(b"internal error", body)
        self.assertNotIn(b"500", body)
        self.assertTrue(any("/api/scan" in line for line in logs.output), logs.output)


class MountStatus(ServerTestCase):
    """frayme#72: the mount-status stream writes a heartbeat, so a client
    that goes away ends the handler thread instead of leaking it."""

    def test_handler_thread_ends_after_client_closes(self):
        before = set(threading.enumerate())
        old_heartbeat = server_module.MOUNT_HEARTBEAT_SECONDS
        server_module.MOUNT_HEARTBEAT_SECONDS = 0.1
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=20)
        try:
            path = "/api/mount-status?path=" + urllib.request.quote(self.work)
            conn.request("GET", path)
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers["Content-Type"], "text/event-stream")
            # Read up to the first event, then leave like a closed tab does.
            while True:
                line = resp.readline()
                self.assertTrue(line, "stream ended before the first event")
                if line.startswith(b"data: "):
                    self.assertTrue(json.loads(line[6:])["exists"])
                    break
            handlers = [t for t in threading.enumerate() if t not in before]
            self.assertEqual(len(handlers), 1, handlers)
            resp.close()
            conn.close()
            handlers[0].join(timeout=20)
            self.assertFalse(
                handlers[0].is_alive(), "handler thread leaked after the client closed"
            )
        finally:
            conn.close()
            server_module.MOUNT_HEARTBEAT_SECONDS = old_heartbeat


class HostOrigin(ServerTestCase):
    """Host and Origin allowlist, built from the server's own port."""

    def raw(self, path, method="GET", body=None, headers=None):
        # http.client, not urllib: it lets the test set Host and Origin
        # exactly, including omitting Origin entirely.
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=120)
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp.status, data

    def test_foreign_host_rejected(self):
        status, _ = self.raw("/api/status", headers={"Host": "evil.example"})
        self.assertEqual(status, 403)
        status, _ = self.raw(
            "/api/cancel", method="POST", body=b"{}", headers={"Host": "evil.example"}
        )
        self.assertEqual(status, 403)

    def test_foreign_or_missing_origin_rejected_on_post(self):
        status, _ = self.raw(
            "/api/cancel", method="POST", body=b"{}", headers={"Origin": "http://evil.example"}
        )
        self.assertEqual(status, 403)
        status, _ = self.raw("/api/cancel", method="POST", body=b"{}")
        self.assertEqual(status, 403)

    def test_same_origin_post_allowed(self):
        origin = f"http://127.0.0.1:{self.server.server_address[1]}"
        status, body = self.raw(
            "/api/cancel", method="POST", body=b"{}", headers={"Origin": origin}
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"ok": True})

    def test_get_from_another_site_rejected(self):
        for site, expected in (("cross-site", 403), ("same-site", 403), ("same-origin", 200)):
            status, _ = self.raw("/api/status", headers={"Sec-Fetch-Site": site})
            self.assertEqual(status, expected, site)

    def test_opening_an_app_bundle_selects_it_instead(self):
        with tempfile.TemporaryDirectory() as folder:
            app = os.path.join(folder, "Thing.app")
            os.mkdir(app)
            body = json.dumps({"filepath": app, "open": True}).encode()
            darwin = mock.patch.object(sys, "platform", "darwin")
            with darwin, mock.patch.object(subprocess, "Popen") as popen:
                status, _ = self.raw(
                    "/api/reveal", method="POST", body=body, headers={"Origin": self.base}
                )
            self.assertEqual(status, 200)
            popen.assert_called_once_with(["open", "-R", app])


if __name__ == "__main__":
    unittest.main()


class ContentLength(ServerTestCase):
    """frayme#48: a malformed Content-Length gets a 400 instead of dropping
    the request, and bodies are capped with a 413."""

    def raw_post(self, path, content_length=None, body=None):
        """POST with an exact Content-Length header (or none), returning the
        (response, connection) so the caller can check what happened next."""
        port = self.server.server_address[1]
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.putrequest("POST", path)
        conn.putheader("Host", f"127.0.0.1:{port}")
        conn.putheader("Origin", self.base)
        if content_length is not None:
            conn.putheader("Content-Length", content_length)
        conn.endheaders()
        if body is not None:
            conn.send(body)
        return conn.getresponse(), conn

    def test_malformed_content_length_is_400(self):
        resp, conn = self.raw_post("/api/reveal", "abc", b"{}")
        try:
            self.assertEqual(resp.status, 400)
        finally:
            conn.close()

    def test_negative_content_length_is_400(self):
        resp, conn = self.raw_post("/api/reveal", "-1", b"{}")
        try:
            self.assertEqual(resp.status, 400)
        finally:
            conn.close()

    def test_missing_content_length_reads_as_zero(self):
        # js/scan.js posts /api/cancel with no body, so no header reads as 0,
        # not a 400: queue-clear takes no input and answers ok.
        resp, conn = self.raw_post("/api/recover-queue-clear")
        try:
            self.assertEqual(resp.status, 200)
        finally:
            conn.close()

    def test_oversized_claim_is_413(self):
        # Only the headers go out, no body: the 413 must come back promptly,
        # which proves the server did not wait to read the claimed 1 MB + 1.
        resp, conn = self.raw_post("/api/reveal", str(MAX_JSON_BODY + 1))
        try:
            self.assertEqual(resp.status, 413)
            resp.read()
        finally:
            conn.close()

    def test_load_scan_accepts_over_the_default_cap(self):
        # A whole scan result set gets the higher cap: a body over 1 MB but
        # under 64 MB is accepted.
        body = json.dumps({"results": [{"filepath": "x" * MAX_JSON_BODY}]}).encode()
        resp, conn = self.raw_post("/api/load-scan", str(len(body)), body)
        try:
            self.assertEqual(resp.status, 200)
        finally:
            conn.close()

    def test_load_scan_over_its_cap_is_413(self):
        resp, conn = self.raw_post("/api/load-scan", str(MAX_LOAD_SCAN_BODY + 1))
        try:
            self.assertEqual(resp.status, 413)
            resp.read()
        finally:
            conn.close()

    def test_normal_body_still_works(self):
        # A valid body parses: /api/reveal answers 404 for the missing file,
        # not 400, so the body was accepted.
        body = json.dumps({"filepath": "/nonexistent"}).encode()
        resp, conn = self.raw_post("/api/reveal", str(len(body)), body)
        try:
            self.assertEqual(resp.status, 404)
        finally:
            conn.close()
