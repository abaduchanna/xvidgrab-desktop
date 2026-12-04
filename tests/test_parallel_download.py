"""Offline tests for the 32-connection segmented downloader (loopback only)."""

import http.server
import os
import socketserver
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import xgrab_core as core  # noqa: E402

BODY = os.urandom(3 * 1024 * 1024 + 123)   # ~3 MB, odd size


class _RangeHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    drop_once = set()          # range starts that get cut short once
    seen = []
    lock = threading.Lock()

    def log_message(self, *args):
        pass

    def do_GET(self):
        rng = self.headers.get("Range")
        if not rng:
            self.send_response(200)
            self.send_header("Content-Length", str(len(BODY)))
            self.end_headers()
            self.wfile.write(BODY)
            return
        a, _, b = rng.split("=")[1].partition("-")
        start = int(a)
        end = int(b) if b else len(BODY) - 1
        with self.lock:
            self.seen.append(start)
            cut = start in self.drop_once
            self.drop_once.discard(start)
        part = BODY[start:end + 1]
        self.send_response(206)
        self.send_header("Content-Range", f"bytes {start}-{end}/{len(BODY)}")
        self.send_header("Content-Length", str(len(part)))
        self.end_headers()
        self.wfile.write(part[: len(part) // 3] if cut else part)
        if cut:
            self.close_connection = True


class _NoRangeHandler(_RangeHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", str(len(BODY)))
        self.end_headers()
        self.wfile.write(BODY)


class _Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _serve(handler):
    srv = _Server(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}/v.mp4"


class ParallelDownloadTests(unittest.TestCase):
    def setUp(self):
        _RangeHandler.seen = []
        _RangeHandler.drop_once = set()
        self.tmp = tempfile.mkdtemp()
        self.dest = os.path.join(self.tmp, "v.mp4")

    def test_plan_uses_32_ranges_for_big_files(self):
        segs = core._plan_segments(100 * 1024 * 1024, 32)
        self.assertEqual(len(segs), 32)
        self.assertEqual(segs[0][0], 0)
        self.assertEqual(segs[-1][1], 100 * 1024 * 1024 - 1)
        for a, b in zip(segs, segs[1:]):
            self.assertEqual(a[1] + 1, b[0])

    def test_small_files_use_fewer_ranges(self):
        self.assertEqual(len(core._plan_segments(600 * 1024, 32)), 2)

    def test_parallel_download_is_byte_exact(self):
        srv, url = _serve(_RangeHandler)
        try:
            got = []
            core.download_file(url, self.dest,
                               progress_cb=lambda d, t: got.append((d, t)))
            with open(self.dest, "rb") as fh:
                self.assertEqual(fh.read(), BODY)
            starts = set(_RangeHandler.seen) - {0}
            self.assertGreaterEqual(len(starts), 10, "ranges not parallel")
            self.assertFalse(os.path.exists(self.dest + ".part"))
            self.assertFalse(os.path.exists(self.dest + ".part.meta"))
            self.assertEqual(got[-1], (len(BODY), len(BODY)))
        finally:
            srv.shutdown()

    def test_dropped_range_resumes(self):
        segs = core._plan_segments(len(BODY), core.DOWNLOAD_CONNECTIONS)
        _RangeHandler.drop_once = {segs[3][0], segs[7][0]}
        srv, url = _serve(_RangeHandler)
        try:
            core.download_file(url, self.dest)
            with open(self.dest, "rb") as fh:
                self.assertEqual(fh.read(), BODY)
        finally:
            srv.shutdown()

    def test_no_range_server_falls_back_to_single_stream(self):
        srv, url = _serve(_NoRangeHandler)
        try:
            core.download_file(url, self.dest)
            with open(self.dest, "rb") as fh:
                self.assertEqual(fh.read(), BODY)
        finally:
            srv.shutdown()

    def test_cancel_keeps_resumable_part(self):
        srv, url = _serve(_RangeHandler)
        try:
            cancel = threading.Event()

            def cb(done, total):
                if done > 0:
                    cancel.set()
            with self.assertRaises(core.XGrabError):
                core.download_file(url, self.dest, progress_cb=cb,
                                   cancel_event=cancel)
            self.assertTrue(os.path.exists(self.dest + ".part.meta"))
            core.download_file(url, self.dest)      # resumes the ranges
            with open(self.dest, "rb") as fh:
                self.assertEqual(fh.read(), BODY)
        finally:
            srv.shutdown()


if __name__ == "__main__":
    unittest.main()
