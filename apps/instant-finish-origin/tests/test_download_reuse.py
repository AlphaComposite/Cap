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
                    self.assertIsNone(app._download_media_path(snap))
                    for headers in ({}, {"Range": "bytes=0-7"}):
                        self.assertEqual(app._serve_download(snap, row.video_id, row.revision_id, headers)[0], 202)
                    self.assertEqual(app._internal_download(row.revision_id)[0], 404)
                    with self.assertRaises(FileNotFoundError):
                        app._artifact(snap, "download.mp4", match, "")

    def test_verification_refuses_identity_changed_during_hash(self):
        self.build()
        def mutate(path):
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            time.sleep(0.05)
            path.write_bytes(b"x" * path.stat().st_size)
            return digest
        with patch("server.lib_origin.sha256_file", side_effect=mutate):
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
        with patch.object(app, "_origin_for", return_value=self.origin), patch("server.lib_origin.sha256_file", wraps=lib_origin.sha256_file) as digest:
            for _ in range(3):
                self.assertEqual(app._download_media_path({"revision": row}), self.dest)
                self.assertEqual(app._artifact({"revision": row}, "download.mp4", match, "")[0], self.dest.read_bytes())
            self.assertEqual(digest.call_count, 1)
            record = json.loads(self.side.read_text())
            record["sha256"] = "0" * 64
            self.side.write_text(json.dumps(record))
            self.assertIsNone(app._download_media_path({"revision": row}))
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
            self.assertIsNone(app._download_media_path({"revision": row}))
            with self.assertRaises(FileNotFoundError):
                app._artifact({"revision": row}, "download.mp4", match, "")
            self.build()
            self.assertEqual(app._download_media_path({"revision": row}), self.dest)
            self.assertEqual(app._artifact({"revision": row}, "download.mp4", match, "")[0], self.dest.read_bytes())
            self.dest.write_bytes(b"modified-output")
            self.assertIsNone(app._download_media_path({"revision": row}))


if __name__ == "__main__":
    unittest.main()
