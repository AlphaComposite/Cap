import copy
import fcntl
import hashlib
import io
import json
import mmap
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import lib_audio
import lib_origin
import server
import service_auth
from publication import MemoryPublication, PublicationRow, RevisionRow, SourceRow
from storage import LocalObjectStore

VIDEO = "cachedvideo01"
REVISION = "cachedrevision01"
KEY = f"private/source/{VIDEO}/original.mp4"
CACHE_ID = hashlib.sha256(KEY.encode()).hexdigest()[:32]
SERVICE = b"s" * 32
NOW = 2_000_000_000
OLD = NOW - 14 * 24 * 60 * 60 - 1


def pin(data, name):
    return {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data), "versionId": f"pinned-{name}"}


class SourceCacheTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixture = tempfile.TemporaryDirectory()
        cls.addClassCleanup(fixture.cleanup)
        cls.fixture = Path(fixture.name) / "fixture.mp4"
        subprocess.run([
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=160x96:r=24",
            "-f", "lavfi", "-i", "sine=f=430:r=44100", "-t", "2", "-threads", "2",
            "-c:v", "libx264", "-bf", "2", "-c:a", "aac", str(cls.fixture),
        ], check=True, timeout=30)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.objects = root / "objects"
        stored = self.objects / KEY
        stored.parent.mkdir(parents=True)
        shutil.copyfile(self.fixture, stored)
        self.original = stored.read_bytes()
        self.sha = pin(self.original, "original.mp4")["sha256"]
        store = MemoryPublication()
        store.sources[VIDEO] = SourceRow(VIDEO, KEY, self.sha, "PURGED")
        self.app = server.OriginApp(store, LocalObjectStore(self.objects), root / "cache", b"g" * 32, SERVICE, now=lambda: NOW)
        self.addCleanup(lib_origin.reset_process_state)
        self.addCleanup(self.app.drain_downloads)
        self.addCleanup(server.drain_thumbnails)
        self.directory = self.app.cache / "sources" / CACHE_ID
        status, body, _, _ = self.prepare()
        self.assertEqual(status, 200, body)
        self.a1 = json.loads(body)["a1Digest"]
        self.files = {name: (self.directory / name).read_bytes() for name in ("original.mp4", *server.SOURCE_MEZZ_FILES)}
        self.pcm = lib_audio.presentation_pcm_path(self.directory / "original.mp4").read_bytes()
        self.facts = {"liveKey": KEY, "currentHls": {"revisionId": REVISION}, "oldKeys": [],
                      "mezz": {"validation": "verified", "sha256": self.sha, "a1Digest": self.a1,
                               "files": {name: pin(self.files[name], name) for name in server.SOURCE_MEZZ_FILES}},
                      "original": pin(self.original, "original.mp4")}

    def setup_cache(self):
        cache = self.app.source_cache
        facts = patch.object(cache, "facts", side_effect=lambda _: copy.deepcopy(self.facts))
        self.addCleanup(facts.stop)
        facts.start()
        web = patch.object(cache, "_web", side_effect=self.web)
        self.addCleanup(web.stop)
        web.start()
        mode = patch.dict(os.environ, {"ORIGIN_SOURCE_CACHE_EVICTION": "delete"})
        self.addCleanup(mode.stop)
        mode.start()
        self.age(self.directory)
        return cache

    def web(self, params):
        name = params["name"]
        self.assertEqual(params["versionId"], f"pinned-{name}")
        self.assertEqual(params["sha256"], self.sha)
        self.assertEqual(params["a1Digest"], self.a1)
        return self.response(self.files[name])

    def response(self, data):
        response = io.BytesIO(data)
        response.status = 200
        response.headers = {"Content-Length": str(len(data))}
        return response

    def age(self, root, at=OLD):
        root.mkdir(parents=True, exist_ok=True)
        (root / ".last-use.json").write_text(json.dumps({"at": at}))

    def request(self, method, path, payload=None):
        body = json.dumps(payload).encode() if payload is not None else b""
        auth = service_auth.sign_request(SERVICE, method, path, body, now=NOW)
        return self.app.handle(method, path, {server.SERVICE_HEADER: auth, "_body": body})

    def prepare(self):
        return self.request("POST", f"/internal/sources/{VIDEO}/prepare", {"sourceId": CACHE_ID, "sourceKey": KEY})

    def evict(self):
        return self.app.source_cache.evict(VIDEO, CACHE_ID, self.facts)[0]

    def test_prepare_and_mezz_read_persist_app_use(self):
        self.assertEqual(json.loads((self.directory / ".last-use.json").read_text())["at"], NOW)
        self.age(self.directory)
        path = f"/internal/sources/{VIDEO}/mezz/{CACHE_ID}/{self.sha}/{self.a1}/mezz.mp4"
        status, body, _, _ = self.request("GET", path)
        self.assertEqual(status, 200)
        body.close()
        self.assertEqual(json.loads((self.directory / ".last-use.json").read_text())["at"], NOW)

    def test_keeps_missing_verified_hls_mezz_receipt_or_original_pin(self):
        self.setup_cache()
        for field, reason in (("currentHls", "no-verified-hls"), ("mezz", "no-mezz-receipt"),
                              ("original", "no-pinned-original-or-relocating")):
            with self.subTest(field=field):
                value = self.facts.pop(field)
                self.assertEqual(self.evict(), reason)
                self.assertTrue(self.directory.is_dir())
                self.facts[field] = value

    def test_keeps_wrong_receipt_and_tampered_mezz_bytes(self):
        self.setup_cache()
        self.facts["mezz"]["a1Digest"] = "0" * 64
        self.assertEqual(self.evict(), "receipt-mismatch")
        self.facts["mezz"]["a1Digest"] = self.a1
        mezz = self.directory / "mezz.mp4"
        data = mezz.read_bytes()
        mezz.write_bytes(bytes([data[0] ^ 1]) + data[1:])
        self.assertEqual(self.evict(), "receipt-mismatch")
        self.assertTrue(self.directory.is_dir())

    def test_keeps_recent_and_unobserved_legacy_sources(self):
        self.setup_cache()
        self.age(self.directory, OLD + 1)
        os.utime(self.directory / "mezz.mp4", (1, 1))
        self.assertEqual(self.evict(), "last-use")
        (self.directory / ".last-use.json").unlink()
        self.assertEqual(self.evict(), "last-use")
        self.assertEqual(json.loads((self.directory / ".last-use.json").read_text())["at"], NOW)

    def test_keeps_open_mapped_and_locked_file(self):
        self.setup_cache()
        path = self.directory / "original.mp4"
        with path.open("rb") as stream:
            self.assertEqual(self.evict(), "open-mapped-or-locked")
            mapping = mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ)
        with mapping:
            self.assertEqual(self.evict(), "open-mapped-or-locked")
        with path.open("rb") as stream:
            fcntl.flock(stream, fcntl.LOCK_SH)
            self.assertEqual(self.evict(), "open-mapped-or-locked")

    def test_keeps_live_origin_even_after_dropping_cache_entry(self):
        self.setup_cache()
        origin = self.app._origin_for(VIDEO, CACHE_ID, [{"start": 0, "end": 2}])
        self.age(self.directory)
        self.assertEqual(self.evict(), "in-memory")
        self.assertTrue(origin.mezz.is_file())
        self.assertFalse(self.app._origins)
        del origin
        self.assertEqual(self.evict(), "evicted")

    def test_keeps_in_flight_prepare(self):
        cache = self.setup_cache()
        lock = self.app._source_prepare_lock(CACHE_ID)
        with lock:
            self.assertEqual(self.evict(), "in-flight")
        with cache.use(VIDEO, CACHE_ID):
            self.age(self.directory)
            self.assertEqual(self.evict(), "in-flight")
        slot, _ = lib_origin.begin_revision_encode(VIDEO, "spec", REVISION)
        try:
            self.assertEqual(self.evict(), "in-flight")
        finally:
            slot.finish()

    def test_keeps_shared_download_export_with_recent_namespace_use(self):
        self.setup_cache()
        namespace = self.app.cache / "ns" / self.a1
        download = namespace / self.sha / ("a" * 64) / ("b" * 64) / "download.mp4"
        download.parent.mkdir(parents=True)
        download.write_bytes(b"complete mp4")
        self.age(namespace, NOW)
        self.assertEqual(self.evict(), "download-last-use")
        self.assertTrue(download.is_file())
        self.age(namespace)
        self.assertEqual(self.evict(), "evicted")
        self.assertFalse(download.exists())

    def test_report_only_does_not_detach_or_delete(self):
        cache = self.setup_cache()
        with patch.dict(os.environ):
            os.environ.pop("ORIGIN_SOURCE_CACHE_EVICTION", None)
            self.assertEqual(self.evict(), "would-evict")
        self.assertTrue(self.directory.is_dir())
        self.assertFalse(cache.marker(CACHE_ID).exists())

    def test_rename_precedes_unlocked_delete_and_editor_restores_during_delete(self):
        self.setup_cache()
        disk_delete = shutil.rmtree
        delete_seen = []

        def observe(path, *args, **kwargs):
            if path.name.startswith("evict-"):
                self.assertTrue((path / "source" / "mezz.mp4").exists())
                self.assertFalse(self.directory.exists())
                lock = self.app._source_prepare_lock(CACHE_ID)
                self.assertTrue(lock.acquire(blocking=False))
                lock.release()
                delete_seen.append(self.prepare()[0])
            return disk_delete(path, *args, **kwargs)

        with patch("source_cache.shutil.rmtree", side_effect=observe):
            self.assertEqual(self.evict(), "evicted")
        self.assertEqual(delete_seen, [200])
        for name, data in self.files.items():
            self.assertEqual((self.directory / name).read_bytes(), data, name)
        self.assertEqual(lib_audio.presentation_pcm_path(self.directory / "original.mp4").read_bytes(), self.pcm)
        self.assertFalse(list((self.app.cache / "source-cache-work").iterdir()))

    def test_restore_hash_mismatch_or_storage_failure_returns_503_and_cleans_temp(self):
        cache = self.setup_cache()
        self.assertEqual(self.evict(), "evicted")
        for failure in (OSError("storage down"), None):
            with self.subTest(failure=failure):
                def broken(params):
                    if params["name"] != "mezz.frames.json":
                        return self.web(params)
                    if failure:
                        raise failure
                    return self.response(b"!" * len(self.files[params["name"]]))
                with patch.object(cache, "_web", side_effect=broken):
                    status, body, _, _ = self.prepare()
                self.assertEqual(status, 503)
                self.assertEqual(json.loads(body)["error"], "source_cache_restore_unavailable")
                self.assertFalse(self.directory.exists())
                self.assertFalse(list((self.app.cache / "source-cache-work").iterdir()))
        self.assertEqual(self.prepare()[0], 200)

    def test_wrong_pcm_digest_refuses_publication(self):
        cache = self.setup_cache()
        self.assertEqual(self.evict(), "evicted")
        marker = cache.marker(CACHE_ID)
        data = json.loads(marker.read_text())
        data["pcm"]["pcm_sha256"] = "0" * 64
        marker.write_text(json.dumps(data))
        self.assertEqual(self.prepare()[0], 503)
        self.assertFalse(self.directory.exists())

    def test_concurrent_request_during_restore_has_clean_miss_and_retry(self):
        cache = self.setup_cache()
        self.assertEqual(self.evict(), "evicted")
        entered, finish = threading.Event(), threading.Event()
        results = []

        def blocked(params):
            if params["name"] == "mezz.frames.json":
                entered.set()
                self.assertTrue(finish.wait(10))
            return self.web(params)

        with patch.object(cache, "_web", side_effect=blocked):
            thread = threading.Thread(target=lambda: results.append(self.prepare()[0]))
            thread.start()
            try:
                self.assertTrue(entered.wait(10))
                self.assertFalse(self.directory.exists())
                lock = self.app._source_prepare_lock(CACHE_ID)
                self.assertTrue(lock.acquire(blocking=False))
                lock.release()
                self.assertEqual(self.prepare()[0], 503)
                self.assertEqual(self.app.handle("GET", "/health", {})[0], 200)
            finally:
                finish.set()
                thread.join(10)
        self.assertEqual(results, [200])
        self.assertEqual(self.prepare()[0], 200)

    def test_request_admitted_during_unlocked_sweep_proof_keeps_the_source(self):
        cache = self.setup_cache()
        original_get = cache.fetch

        def prove(*args):
            lock = self.app._source_prepare_lock(CACHE_ID)
            self.assertTrue(lock.acquire(blocking=False))
            lock.release()
            self.assertEqual(self.prepare()[0], 200)
            return original_get(*args)

        with patch.object(cache, "fetch", side_effect=prove):
            self.assertEqual(self.evict(), "source-changed")
        self.assertTrue(self.directory.is_dir())

    def test_checks_current_hls_again_after_original_readback(self):
        cache = self.setup_cache()
        with patch.object(cache, "facts", return_value={**self.facts, "currentHls": None}):
            self.assertEqual(self.evict(), "eligibility-changed")
        self.assertTrue(self.directory.is_dir())

    def test_nonreproducible_pcm_keeps_the_local_directory(self):
        self.setup_cache()
        with patch("source_cache._pcm_matches_mezz", return_value=False):
            self.assertEqual(self.evict(), "pcm-not-reproducible")
        self.assertTrue(self.directory.is_dir())

    def test_signed_download_job_restores_and_rebuilds_an_evicted_export(self):
        self.setup_cache()
        ranges = [{"start": 0, "end": 2}]
        namespace = self.app._origin_for(VIDEO, CACHE_ID, ranges).namespace
        self.app.store.put_revision(RevisionRow(REVISION, VIDEO, "intent", CACHE_ID, 1, "CURRENT"))
        self.app.store.put_publication(PublicationRow(VIDEO, REVISION, 1, 1, 1, 1))
        self.app._persist_ranges(REVISION, ranges)
        server._write_namespace(self.app.cache, REVISION, namespace.split("/")[2])
        route = f"/internal/revisions/{REVISION}/download"

        def download():
            self.assertEqual(self.request("POST", route, {"automatic": True})[0], 202)
            self.app.drain_downloads()
            status, body, _, headers = self.request("GET", route)
            self.assertEqual(status, 200, body)
            self.assertEqual(headers["X-Cap-Namespace"], namespace)
            return b"".join(body)

        before = download()
        self.age(self.directory)
        self.age(self.app.cache / "ns" / self.a1)
        self.assertEqual(self.evict(), "evicted")
        self.assertFalse((self.app.cache / "ns" / namespace / "download.mp4").exists())
        self.assertEqual(download(), before)

    def test_sweep_retires_upload_twin_by_same_rule(self):
        cache = self.setup_cache()
        old = f"owner/{VIDEO}/result.mp4"
        old_id = hashlib.sha256(old.encode()).hexdigest()[:32]
        duplicate = self.directory.with_name(old_id)
        shutil.copytree(self.directory, duplicate)
        prep = duplicate / "mezz.prep.json"
        record = json.loads(prep.read_text())
        record["prepare_ms"] = 1.25
        prep.write_text(json.dumps(record))
        self.facts["oldKeys"] = [old]
        self.age(self.directory, NOW)
        cache.sweep()
        self.assertTrue(self.directory.exists())
        self.assertFalse(duplicate.exists())

    def test_internal_playback_restores_and_preserves_namespace(self):
        self.setup_cache()
        origin = self.app._origin_for(VIDEO, CACHE_ID, [{"start": 0, "end": 2}])
        expected = origin.ensure_init(), origin.ensure(0), origin.namespace
        self.app.store.put_revision(RevisionRow(REVISION, VIDEO, "intent", CACHE_ID, 1, "CURRENT"))
        self.app._persist_ranges(REVISION, [{"start": 0, "end": 2}])
        server._write_namespace(self.app.cache, REVISION, origin.rev)
        del origin
        self.age(self.directory)
        self.assertEqual(self.evict(), "evicted")
        for name, data in (("init.mp4", expected[0]), ("seg/0.m4s", expected[1])):
            status, body, _, headers = self.request("GET", f"/internal/revisions/{REVISION}/artifact/{name}")
            self.assertEqual(status, 200, body)
            self.assertEqual(body, data)
            self.assertEqual(headers["X-Cap-Namespace"], expected[2])


if __name__ == "__main__":
    unittest.main()
