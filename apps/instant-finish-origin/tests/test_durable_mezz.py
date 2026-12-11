import hashlib
import http.client
import json
import sys
import tempfile
import threading
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import service_auth
from index import write_keyframe_index
from publication import MemoryPublication
from server import OriginApp, StreamedBody, serve
from storage import LocalObjectStore

VIDEO = "mezzvideo01"
SOURCE = "d" * 32
MAPPED = "mapped-source"
SHA = "a" * 64
SERVICE = b"s" * 32
MEZZ = b"\x00\x00\x00\x18ftypmp42" * 30_000
A1 = hashlib.sha256(MEZZ).hexdigest()


class DurableMezzTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.app = OriginApp(MemoryPublication(), LocalObjectStore(root), root / "cache",
                             b"g" * 32, SERVICE, now=lambda: 1000)
        self.app._remember_source(VIDEO, MAPPED, "fixture.mp4")
        self.directory = self.app.cache / "sources" / MAPPED
        self.directory.mkdir(parents=True)
        mezz = self.directory / "mezz.mp4"
        mezz.write_bytes(MEZZ)
        mezz.with_suffix(".source-bind.json").write_text(json.dumps({"source_sha256": SHA, "mezz_sha256": A1}))
        mezz.with_suffix(".frames.json").write_text('{"pts_tick":[0],"dur_tick":[1],"timescale":30}\n')
        write_keyframe_index(mezz, [{"index": 0, "pts": 0}], A1, 12.3)
        self.files = {path.name: path.read_bytes() for path in self.directory.iterdir()}

    def path(self, name="mezz.mp4", source=SOURCE, sha=SHA, a1=A1):
        return f"/internal/sources/{VIDEO}/mezz/{source}/{sha}/{a1}/{name}"

    def headers(self, path, method="GET"):
        return {service_auth.SERVICE_HEADER: service_auth.sign_request(SERVICE, method, path, now=1000)}

    def get(self, path):
        return self.app.handle("GET", path, self.headers(path))

    def test_requires_path_bound_internal_authentication(self):
        path = self.path()
        self.assertEqual(self.app.handle("GET", path, {})[0], 401)
        self.assertEqual(self.app.handle("GET", path, self.headers(self.path("mezz.prep.json")))[0], 401)
        self.assertEqual(self.app.handle("POST", path, self.headers(path, "POST"))[0], 404)
        status, body, _, _ = self.get(path)
        self.assertEqual(status, 200)
        body.close()

    def test_only_allows_the_five_mezz_files(self):
        for name in ("download.mp4", "original.mp4", "mezz.pcm", "mezz.audio.json"):
            (self.directory / name).write_bytes(b"private")
            self.assertEqual(self.get(self.path(name))[0], 404, name)

    def test_refuses_path_traversal_and_symlinks(self):
        for path in (self.path("../mezz.mp4"), self.path("%2e%2e/mezz.mp4"), self.path(source="../sources")):
            self.assertIn(self.get(path)[0], (404, 405), path)
        outside = self.directory.with_name("outside")
        self.directory.rename(outside)
        self.app._remember_source(VIDEO, "../sources/outside", "fixture.mp4")
        self.assertEqual(self.get(self.path())[0], 409)
        self.app._remember_source(VIDEO, MAPPED, "fixture.mp4")
        self.directory.symlink_to(outside, target_is_directory=True)
        self.assertEqual(self.get(self.path())[0], 409)
        self.directory.unlink()
        outside.rename(self.directory)
        source = self.directory / "mezz.mp4"
        source.rename(outside)
        source.symlink_to(outside)
        self.assertEqual(self.get(self.path())[0], 409)

    def test_missing_and_incomplete_directories(self):
        name = self.directory / "mezz.frames.json"
        name.unlink()
        self.assertEqual(self.get(self.path())[0], 409)
        name.touch()
        self.assertEqual(self.get(self.path())[0], 409)
        self.directory.rename(self.directory.with_name("absent"))
        status, _, _, headers = self.get(self.path())
        self.assertEqual(status, 404)
        self.assertEqual(headers.get("X-Cap-Mezz-Route"), "1")

    def test_wrong_source_or_a1_identity_is_refused(self):
        self.assertEqual(self.get(self.path(sha="b" * 64))[0], 409)
        self.assertEqual(self.get(self.path(a1="b" * 64))[0], 409)

    def test_streams_exact_bytes_over_http_without_original(self):
        httpd = serve(self.app, "127.0.0.1", 0)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        snapshots = set()
        for name, expected in self.files.items():
            with self.subTest(name=name):
                path = self.path(name)
                conn = http.client.HTTPConnection("127.0.0.1", httpd.server_port, timeout=5)
                try:
                    conn.request("GET", path, headers=self.headers(path))
                    response = conn.getresponse()
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.getheader("Content-Length"), str(len(expected)))
                    self.assertEqual(response.getheader("Cache-Control"), "private, no-store")
                    snapshots.add(response.getheader("X-Cap-Mezz-Snapshot"))
                    self.assertEqual(response.read(), expected)
                finally:
                    conn.close()
        self.assertEqual(len(snapshots), 1)
        self.assertRegex(snapshots.pop(), r"^[a-f0-9]{64}$")

    def test_saturated_export_keeps_health_and_playback_admission(self):
        self.app.max_inflight = 8
        httpd = serve(self.app, "127.0.0.1", 0)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        entered = threading.Event()
        release = threading.Event()
        iterate = StreamedBody.__iter__

        def held_stream(body):
            entered.set()
            release.wait(5)
            yield from iterate(body)

        def request(conn, path, headers=None):
            conn.request("GET", path, headers=headers or {})
            return conn.getresponse()

        with ExitStack() as stack:
            for _ in range(7):
                stack.enter_context(httpd.admit)
            export = http.client.HTTPConnection(*httpd.server_address, timeout=5)
            probe = http.client.HTTPConnection(*httpd.server_address, timeout=5)
            stack.callback(export.close)
            stack.callback(probe.close)
            stack.callback(release.set)
            stack.enter_context(patch.object(StreamedBody, "__iter__", held_stream))
            media = stack.enter_context(patch.object(self.app, "_media", return_value=(200, b"playback", "text/plain", {})))
            path = self.path()
            response = request(export, path, self.headers(path))
            self.assertEqual(response.status, 200)
            self.assertTrue(entered.wait(2))
            health = request(probe, "/health")
            self.assertEqual(health.status, 200)
            self.assertEqual(json.loads(health.read()), {"ok": True})
            for kind in ("playlist.m3u8", "init.mp4", "seg/0.m4s"):
                playback = request(probe, f"/media/{VIDEO}/r/revision01/{kind}")
                self.assertEqual((playback.status, playback.read()), (200, b"playback"))
            self.assertEqual(media.call_count, 3)
            busy = request(probe, path, self.headers(path))
            self.assertEqual(busy.status, 503)
            self.assertGreater(int(busy.getheader("Retry-After")), 0)
            busy.read()
            release.set()
            self.assertEqual(response.read(), MEZZ)

    def test_refuses_sidecars_rejected_by_production_loaders(self):
        stale = {
            "mezz.keyframes.json": b'[{"index":0,"pts":99}]',
            "mezz.prep.json": self.files["mezz.prep.json"].replace(A1.encode(), SHA.encode()),
            "mezz.frames.json": b'{"pts_tick":[0],"dur_tick":[]}',
        }
        for name, data in stale.items():
            with self.subTest(name=name):
                path = self.directory / name
                path.write_bytes(data)
                try:
                    for export in self.files:
                        status, body, _, _ = self.get(self.path(export))
                        if isinstance(body, StreamedBody):
                            body.close()
                        self.assertEqual(status, 409)
                finally:
                    path.write_bytes(self.files[name])

    def test_uses_cache_source_id_without_a_video_mapping(self):
        (self.app.cache / "by-video" / f"{VIDEO}.json").unlink()
        self.directory.rename(self.directory.with_name(SOURCE))
        status, body, _, _ = self.get(self.path())
        self.assertEqual(status, 200)
        self.assertEqual(b"".join(body), MEZZ)

    def test_uses_open_descriptor_and_releases_prepare_lock_before_streaming(self):
        lock = self.app._source_prepare_lock(MAPPED)
        with lock:
            self.assertEqual(self.get(self.path())[0], 409)
        with (
            patch("hashlib.file_digest", side_effect=AssertionError("request hashed a file")),
            patch("lib_origin.sha256_file", side_effect=AssertionError("request hashed a file")),
        ):
            status, body, _, _ = self.get(self.path())
            self.assertEqual(status, 200)
            self.assertIsInstance(body, StreamedBody)
            self.addCleanup(body.close)
            self.assertTrue(lock.acquire(blocking=False))
            try:
                stream = iter(body)
                first = next(stream)
                replacement = self.directory / "replacement"
                replacement.write_bytes(b"new prep")
                replacement.replace(self.directory / "mezz.mp4")
                self.assertEqual(first + b"".join(stream), MEZZ)
            finally:
                lock.release()
        self.assertTrue(body.stream.closed)
