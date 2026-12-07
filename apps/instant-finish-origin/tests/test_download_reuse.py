from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import lib_origin
import server
from publication import MemoryPublication, PublicationRow, RevisionRow
from storage import LocalObjectStore


class DownloadReuseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.origin = SimpleNamespace(
            cache=self.root / "namespace", namespace="mezz/audio/rev/encoder",
            segments=[0, 1], playback_waiting=lambda: False,
            read_init_for_download=lambda: b"init",
            read_segment_for_download=lambda index: b"segment",
        )
        self.origin.cache.mkdir()
        self.dest = self.origin.cache / "download.mp4"
        self.side = lib_origin.sidecar_path(self.dest)
        self.slot = lib_origin.EncodeSlot("videoreuse01", "download:revisionreuse01", "revisionreuse01")
        self.addCleanup(lib_origin.reset_revision_encodes)
        self.addCleanup(self.slot.finish)
        self.calls = []

    def remux(self, cmd, *args, **kwargs):
        self.calls.append(cmd)
        Path(cmd[-1]).write_bytes(b"complete-remux-output")
        return subprocess.CompletedProcess(cmd, 0)

    def build(self):
        with patch("server.limits.run_cmd", side_effect=self.remux):
            server.remux_download(cast(lib_origin.Origin, self.origin), self.slot)

    def bind(self, namespace=None):
        self.side.write_text(json.dumps({
            "namespace": namespace or self.origin.namespace,
            "size": self.dest.stat().st_size,
            "sha256": hashlib.sha256(self.dest.read_bytes()).hexdigest(),
        }))

    def test_completed_download_is_bound_and_reused_without_reading_segments(self):
        self.build()
        self.assertTrue(self.side.is_file())
        marker = json.loads(self.side.read_text())
        self.assertEqual(marker["namespace"], self.origin.namespace)
        self.assertEqual(marker["size"], self.dest.stat().st_size)
        self.assertEqual(marker["sha256"], hashlib.sha256(self.dest.read_bytes()).hexdigest())
        stat = self.dest.stat()
        with patch.object(self.origin, "read_init_for_download", side_effect=AssertionError("rebuild")), patch.object(self.origin, "read_segment_for_download", side_effect=AssertionError("rebuild")):
            self.build()
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.dest.stat(), stat)

    def test_unbound_empty_truncated_tampered_and_wrong_namespace_are_rebuilt(self):
        for case in ("unbound", "empty", "truncated", "tampered", "namespace", "invalid", "nonobject"):
            with self.subTest(case=case):
                self.dest.write_bytes(b"old-remux-output")
                self.bind("other/namespace" if case == "namespace" else None)
                if case == "unbound":
                    self.side.unlink()
                elif case == "empty":
                    self.dest.write_bytes(b"")
                elif case == "truncated":
                    self.dest.write_bytes(b"old-remux")
                elif case == "tampered":
                    self.dest.write_bytes(b"bad-remux-output")
                    self.assertEqual(self.dest.stat().st_size, json.loads(self.side.read_text())["size"])
                elif case == "invalid":
                    self.side.write_text("{")
                elif case == "nonobject":
                    self.side.write_text("[]")
                before = len(self.calls)
                self.build()
                self.assertEqual(len(self.calls), before + 1)
                self.assertEqual(self.dest.read_bytes(), b"complete-remux-output")
                self.assertFalse(list(self.origin.cache.glob(".download-*")))

    def test_failed_or_interrupted_build_has_no_reusable_completion_marker(self):
        for phase in ("ffmpeg", "publish"):
            with self.subTest(phase=phase):
                self.dest.unlink(missing_ok=True)
                self.side.unlink(missing_ok=True)
                def fail(cmd, *args, **kwargs):
                    Path(cmd[-1]).write_bytes(b"partial-output")
                    return subprocess.CompletedProcess(cmd, 1 if phase == "ffmpeg" else 0)
                with patch("server.limits.run_cmd", side_effect=fail), patch("server.atomic_write", side_effect=OSError("interrupted")):
                    with self.assertRaises((RuntimeError, OSError)):
                        server.remux_download(cast(lib_origin.Origin, self.origin), self.slot)
                self.assertFalse(self.side.exists())
                self.build()
                self.assertEqual(self.dest.read_bytes(), b"complete-remux-output")
                self.assertTrue(self.side.exists())

    def test_worker_retry_reports_verified_ready_but_partial_starts_one_rebuild(self):
        store = MemoryPublication()
        store.put_revision(RevisionRow("revisionreuse01", "videoreuse01", "intent", "sourcereuse01", 1, "CURRENT"))
        store.put_publication(PublicationRow("videoreuse01", "revisionreuse01", 1, 2, 3, 1))
        app = server.OriginApp(store, LocalObjectStore(self.root), self.root / "cache", b"g" * 32, b"s" * 32)
        self.addCleanup(app.drain_downloads, 3)
        app._persist_ranges("revisionreuse01", [])
        self.build()
        with patch.object(app, "_origin_for", return_value=self.origin), patch("server._lower_child_priority"), patch("server.limits.run_cmd", side_effect=self.remux):
            failed = server.DownloadJob()
            failed.failed = True
            app._downloads["revisionreuse01"] = failed
            self.assertEqual(app._request_download("revisionreuse01", automatic=True)[0], 200)
            self.assertEqual(app.download_builds, 0)
            self.assertNotIn("revisionreuse01", app._downloads)
            self.dest.write_bytes(b"partial-output")
            entered, release = threading.Event(), threading.Event()
            self.addCleanup(release.set)
            def gate():
                entered.set()
                release.wait(2)
            app.download_gate = gate
            self.assertEqual(app._request_download("revisionreuse01", automatic=True)[0], 202)
            self.assertTrue(entered.wait(1))
            self.assertEqual(app._request_download("revisionreuse01", automatic=True)[0], 202)
            release.set()
            app.drain_downloads(3)
            self.assertEqual(app._request_download("revisionreuse01", automatic=True)[0], 200)
            self.assertEqual(app.download_builds, 1)
            self.assertEqual(self.dest.read_bytes(), b"complete-remux-output")
            self.assertEqual(len(self.calls), 2)

    def test_sweep_requires_matching_receipt_and_idle_download_then_worker_rebuilds(self):
        store = MemoryPublication()
        row = RevisionRow("revisionreuse01", "videoreuse01", "intent", "sourcereuse01", 1, "CURRENT")
        store.put_revision(row)
        store.put_publication(PublicationRow(row.video_id, row.revision_id, 1, 2, 3, 1))
        app = server.OriginApp(store, LocalObjectStore(self.root), self.root / "cache", b"g" * 32, b"s" * 32)
        self.addCleanup(app.drain_downloads, 3)
        rev = "c" * 64
        self.origin.namespace = "/".join(("a" * 64, "b" * 64, rev, "d" * 64))
        self.origin.rev = rev
        self.origin.cache = app.cache / "ns" / self.origin.namespace
        self.origin.cache.mkdir(parents=True)
        self.dest = self.origin.cache / "download.mp4"
        self.side = lib_origin.sidecar_path(self.dest)
        server._write_namespace(app.cache, row.revision_id, rev)
        app._persist_ranges(row.revision_id, [])
        self.build()
        receipt = json.loads(self.side.read_text())
        proof = json.dumps(receipt).encode(), "application/json", self.origin.namespace
        sweep = getattr(app, "sweep_disk_cache", lambda: None)
        with patch.dict(os.environ, {"ORIGIN_OBJECT_URL_ENDPOINT": "https://web.test"}), \
             patch.object(app, "_durable_artifact", return_value=None) as durable, \
             patch.object(app, "_origin_for", return_value=self.origin), \
             patch("server._lower_child_priority"), patch("server.limits.run_cmd", side_effect=self.remux):
            sweep()
            self.assertTrue(self.dest.is_file())
            wrong = json.dumps({**receipt, "sha256": "e" * 64}).encode()
            durable.return_value = (wrong, proof[1], proof[2])
            sweep()
            self.assertTrue(self.dest.is_file())
            durable.return_value = proof
            job = server.DownloadJob()
            job.thread = threading.current_thread()
            with patch.object(app, "_downloads", {row.revision_id: job}):
                sweep()
                self.assertTrue(self.dest.is_file())
            status, body, _, _ = app._internal_download(row.revision_id)
            self.assertEqual(status, 200)
            try:
                sweep()
                self.assertTrue(self.dest.is_file())
                self.assertEqual(b"".join(body), b"complete-remux-output")
            finally:
                body.close()
            sweep()
            self.assertFalse(self.dest.exists())
            self.assertFalse(self.side.exists())
            self.assertEqual(app._request_download(row.revision_id, automatic=True)[0], 202)
            app.drain_downloads(3)
            self.assertEqual(app._request_download(row.revision_id, automatic=True)[0], 200)
            self.assertEqual(len(self.calls), 2)

    def test_streaming_paths_refuse_same_length_corruption(self):
        store = MemoryPublication()
        row = RevisionRow("revisionreuse01", "videoreuse01", "intent", "sourcereuse01", 1, "CURRENT")
        store.put_revision(row)
        store.put_publication(PublicationRow(row.video_id, row.revision_id, 1, 2, 3, 1))
        app = server.OriginApp(store, LocalObjectStore(self.root), self.root / "cache", b"g" * 32, b"s" * 32)
        app._persist_ranges(row.revision_id, [])
        self.origin.namespace = "/".join(char * 64 for char in "abcd")
        self.origin.rev = "c" * 64
        self.origin.cache = app.cache / "ns" / self.origin.namespace
        self.origin.cache.mkdir(parents=True)
        self.dest = self.origin.cache / "download.mp4"
        self.side = lib_origin.sidecar_path(self.dest)
        server._write_namespace(app.cache, row.revision_id, self.origin.rev)
        snap = {"revision": row}
        match = re.match(server.MEDIA_RE, f"/media/{row.video_id}/r/{row.revision_id}/download.mp4")
        assert match is not None
        with patch.object(app, "_origin_for", return_value=self.origin):
            for warm in (False, True):
                with self.subTest(warm=warm):
                    self.build()
                    if warm:
                        self.assertTrue(server._download_ready(cast(lib_origin.Origin, self.origin)))
                    stat = self.dest.stat()
                    time.sleep(0.05)
                    self.dest.write_bytes(b"x" * stat.st_size)
                    os.utime(self.dest, ns=(stat.st_atime_ns, stat.st_mtime_ns))
                    self.assertEqual(self.dest.stat().st_size, stat.st_size)
                    self.assertEqual(self.dest.stat().st_mtime_ns, stat.st_mtime_ns)
                    self.assertNotEqual(self.dest.stat().st_ctime_ns, stat.st_ctime_ns)
                    self.assertIsNone(app._open_download_media(snap))
                    for headers in ({}, {"Range": "bytes=0-7"}):
                        self.assertEqual(app._serve_download(snap, row.video_id, row.revision_id, headers)[0], 202)
                    self.assertEqual(app._internal_download(row.revision_id)[0], 404)
                    with self.assertRaises(FileNotFoundError):
                        app._artifact(snap, "download.mp4", match, "")

    def serving_app(self):
        store = MemoryPublication()
        row = RevisionRow("revisionreuse01", "videoreuse01", "intent", "sourcereuse01", 1, "CURRENT")
        store.put_revision(row)
        store.put_publication(PublicationRow(row.video_id, row.revision_id, 1, 2, 3, 1))
        app = server.OriginApp(store, LocalObjectStore(self.root), self.root / "cache", b"g" * 32, b"s" * 32)
        app._persist_ranges(row.revision_id, [])
        self.origin.namespace = "/".join(char * 64 for char in "abcd")
        self.origin.rev = "c" * 64
        self.origin.cache = app.cache / "ns" / self.origin.namespace
        self.origin.cache.mkdir(parents=True)
        self.dest = self.origin.cache / "download.mp4"
        self.side = lib_origin.sidecar_path(self.dest)
        server._write_namespace(app.cache, row.revision_id, self.origin.rev)
        self.origin_patch = patch.object(app, "_origin_for", return_value=self.origin)
        self.origin_patch.start()
        self.addCleanup(self.origin_patch.stop)
        snap = {"revision": row, "current_revision_id": row.revision_id, "generation": 1,
                "publication_epoch": 2, "policy_epoch": 3}
        return app, row, snap

    def replace_movie(self, rename):
        time.sleep(0.05)
        if rename:
            replacement = self.dest.with_suffix(".replacement")
            replacement.write_bytes(b"x" * self.dest.stat().st_size)
            replacement.replace(self.dest)
        else:
            self.dest.write_bytes(b"x" * self.dest.stat().st_size)

    def test_readiness_reuses_verified_hash_and_rejects_changed_identity(self):
        app, row, _ = self.serving_app()
        self.build()
        with patch("server.hashlib.file_digest", wraps=hashlib.file_digest) as digest:
            self.assertEqual(app._request_download(row.revision_id)[0], 200)
            self.assertEqual(digest.call_count, 1)
            for _ in range(2):
                self.assertEqual(app._request_download(row.revision_id)[0], 200)
            self.assertEqual(digest.call_count, 1)
            replacement = self.dest.with_suffix(".replacement")
            replacement.write_bytes(self.dest.read_bytes())
            replacement.replace(self.dest)
            with patch("server.threading.Thread.start"):
                self.assertEqual(app._request_download(row.revision_id)[0], 202)
            self.assertEqual(digest.call_count, 1)

    def test_movie_changed_after_admission_is_not_served(self):
        app, row, snap = self.serving_app()
        for route in ("public", "range", "internal", "artifact"):
            for rename in (False, True):
                with self.subTest(route=route, rename=rename):
                    self.dest.write_bytes(b"complete-remux-output")
                    self.bind()
                    self.assertTrue(server._download_ready(cast(lib_origin.Origin, self.origin)))
                    expected = self.dest.read_bytes()
                    before = len(list(Path("/proc/self/fd").iterdir()))
                    if route == "artifact":
                        identity = server._download_identity
                        changed = False
                        def mutate(*args):
                            nonlocal changed
                            value = identity(*args)
                            if not changed:
                                changed = True
                                self.replace_movie(rename)
                            return value
                        match = server.MEDIA_RE.fullmatch(f"/media/{row.video_id}/r/{row.revision_id}/download.mp4")
                        assert match is not None
                        with patch("server._download_identity", side_effect=mutate):
                            try:
                                data = app._artifact(snap, "download.mp4", match, "")[0]
                            except (FileNotFoundError, lib_origin.CacheIntegrityError):
                                data = expected
                        self.assertTrue(changed)
                    else:
                        if route == "internal":
                            status, body, _, _ = app._internal_download(row.revision_id)
                        else:
                            headers = {"Range": "bytes=2-9"} if route == "range" else {}
                            status, body, _, _ = app._serve_download(snap, row.video_id, row.revision_id, headers)
                        self.assertEqual(status, 206 if route == "range" else 200)
                        assert isinstance(body, server.StreamedBody)
                        if route == "range":
                            expected = expected[2:10]
                        self.replace_movie(rename)
                        try:
                            data = b"".join(body)
                        except lib_origin.CacheIntegrityError:
                            data = expected
                        self.assertTrue(body.stream.closed)
                    self.assertEqual(data, expected)
                    self.assertEqual(len(list(Path("/proc/self/fd").iterdir())), before)

    def test_response_closes_movie_on_completion_head_and_abort(self):
        app, row, snap = self.serving_app()
        self.dest.write_bytes(b"complete-remux-output" * 40000)
        self.bind()
        self.assertTrue(server._download_ready(cast(lib_origin.Origin, self.origin)))
        httpd = server.serve(app, "127.0.0.1", 0)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        for outcome in ("complete", "head", "body_abort", "header_abort", "reset"):
            with self.subTest(outcome=outcome):
                before = len(list(Path("/proc/self/fd").iterdir()))
                status, body, content_type, extra = app._serve_download(snap, row.video_id, row.revision_id, {})
                self.assertEqual(status, 200)
                assert isinstance(body, server.StreamedBody)
                self.assertEqual(len(list(Path("/proc/self/fd").iterdir())), before + 1)
                stream = body.stream
                fd = stream.fileno()
                handler_type = cast(type, httpd.RequestHandlerClass)
                handler = object.__new__(handler_type)
                handler.command = "HEAD" if outcome == "head" else "GET"
                handler.send_response = lambda status: None
                handler.send_header = lambda *args: None
                handler.end_headers = lambda: None
                handler.wfile = SimpleNamespace(write=lambda chunk: None)
                def abort(*args):
                    raise ConnectionResetError() if outcome == "reset" else BrokenPipeError()
                if outcome == "header_abort":
                    handler.end_headers = abort
                elif outcome in {"body_abort", "reset"}:
                    handler.wfile.write = abort
                try:
                    handler._emit(status, body, content_type, extra)
                except ConnectionResetError:
                    self.assertEqual(outcome, "reset")
                self.assertTrue(stream.closed)
                with self.assertRaises(OSError):
                    os.fstat(fd)
                self.assertEqual(len(list(Path("/proc/self/fd").iterdir())), before)

    def test_rejected_response_closes_admitted_movie(self):
        app, row, snap = self.serving_app()
        self.build()
        self.assertTrue(server._download_ready(cast(lib_origin.Origin, self.origin)))
        cases = (
            ({"Range": "bytes=9999-"}, patch.object(app, "_recheck", wraps=app._recheck), 416),
            ({}, patch.object(app, "_recheck", return_value=None), 410),
            ({}, patch.object(app, "_recheck", side_effect=RuntimeError("recheck failed")), 500),
        )
        before = len(list(Path("/proc/self/fd").iterdir()))
        for headers, recheck, expected in cases:
            with self.subTest(status=expected), recheck:
                self.assertEqual(app._serve_download(snap, row.video_id, row.revision_id, headers)[0], expected)
                self.assertEqual(len(list(Path("/proc/self/fd").iterdir())), before)
        with patch.object(app, "_download_current", side_effect=[True, False]):
            self.assertEqual(app._internal_download(row.revision_id)[0], 409)
        self.assertEqual(len(list(Path("/proc/self/fd").iterdir())), before)
        with patch("server.os.fdopen", side_effect=OSError("fdopen failed")):
            self.assertIsNone(app._open_download_media(snap))
        self.assertEqual(len(list(Path("/proc/self/fd").iterdir())), before)

    def test_verification_refuses_identity_changed_during_hash(self):
        self.build()
        file_digest = hashlib.file_digest
        def mutate(stream, algorithm):
            digest = file_digest(stream, algorithm)
            time.sleep(0.05)
            self.dest.write_bytes(b"x" * self.dest.stat().st_size)
            return digest
        with patch("server.hashlib.file_digest", side_effect=mutate):
            self.assertFalse(server._download_ready(cast(lib_origin.Origin, self.origin)))
        self.assertFalse(server._download_ready(cast(lib_origin.Origin, self.origin), verify_hash=False))

    def test_streaming_identity_reuses_hash_and_fences_marker_changes(self):
        store = MemoryPublication()
        row = RevisionRow("revisionreuse01", "videoreuse01", "intent", "sourcereuse01", 1, "CURRENT")
        app = server.OriginApp(store, LocalObjectStore(self.root), self.root / "cache", b"g" * 32, b"s" * 32)
        app._persist_ranges(row.revision_id, [])
        self.origin.rev = "content-revision"
        server._write_namespace(app.cache, row.revision_id, self.origin.rev)
        self.build()
        match = re.match(server.MEDIA_RE, f"/media/{row.video_id}/r/{row.revision_id}/download.mp4")
        assert match is not None
        with patch.object(app, "_origin_for", return_value=self.origin), patch("server.hashlib.file_digest", wraps=hashlib.file_digest) as digest:
            for _ in range(3):
                body = app._open_download_media({"revision": row})
                assert body is not None
                self.assertEqual(body.path, self.dest)
                self.assertEqual(b"".join(body), self.dest.read_bytes())
                self.assertEqual(app._artifact({"revision": row}, "download.mp4", match, "")[0], self.dest.read_bytes())
            self.assertEqual(digest.call_count, 1)
            record = json.loads(self.side.read_text())
            record["sha256"] = "0" * 64
            self.side.write_text(json.dumps(record))
            self.assertIsNone(app._open_download_media({"revision": row}))
            with self.assertRaises(FileNotFoundError):
                app._artifact({"revision": row}, "download.mp4", match, "")

    def test_media_path_refuses_unverified_download(self):
        store = MemoryPublication()
        row = RevisionRow("revisionreuse01", "videoreuse01", "intent", "sourcereuse01", 1, "CURRENT")
        app = server.OriginApp(store, LocalObjectStore(self.root), self.root / "cache", b"g" * 32, b"s" * 32)
        app._persist_ranges(row.revision_id, [])
        self.origin.rev = "content-revision"
        server._write_namespace(app.cache, row.revision_id, self.origin.rev)
        self.dest.write_bytes(b"partial-output")
        match = re.match(server.MEDIA_RE, f"/media/{row.video_id}/r/{row.revision_id}/download.mp4")
        assert match is not None
        with patch.object(app, "_origin_for", return_value=self.origin):
            self.assertIsNone(app._open_download_media({"revision": row}))
            with self.assertRaises(FileNotFoundError):
                app._artifact({"revision": row}, "download.mp4", match, "")
            self.build()
            body = app._open_download_media({"revision": row})
            assert body is not None
            self.assertEqual(body.path, self.dest)
            body.close()
            self.assertEqual(app._artifact({"revision": row}, "download.mp4", match, "")[0], self.dest.read_bytes())
            self.dest.write_bytes(b"modified-output")
            self.assertIsNone(app._open_download_media({"revision": row}))


if __name__ == "__main__":
    unittest.main()
