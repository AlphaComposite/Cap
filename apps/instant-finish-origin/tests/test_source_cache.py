import copy
import fcntl
import hashlib
import http.client
import io
import json
import mmap
import os
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import lib_audio
import lib_origin
import server
import service_auth
import source_cache
from publication import MemoryPublication, MySQLPublication, PublicationRow, RevisionRow, SourceRow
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


def evict_until_killed(cache_dir, objects_dir, facts_json, stop_at):
    facts = json.loads(facts_json)
    store = MemoryPublication()
    app = server.OriginApp(store, LocalObjectStore(Path(objects_dir)), Path(cache_dir), b"g" * 32, SERVICE, now=lambda: NOW)
    cache = app.source_cache
    original = (Path(objects_dir) / KEY).read_bytes()
    rename, rmtree = Path.rename, shutil.rmtree
    rename_back = getattr(source_cache, "_rename_back", None)

    def stop(step):
        if step == stop_at:
            print(step, flush=True)
            signal.pause()

    def move(path, target):
        if path.name == CACHE_ID:
            stop("before-first-rename")
        if Path(target).name.startswith("evict-"):
            stop("before-commit")
        result = rename(path, target)
        if Path(target).parent.name.startswith("pending-evict-"):
            stop(f"moved-{Path(target).name}")
        if Path(target).name.startswith("evict-"):
            stop("marked-committed")
        if path.name == "source" and path.parent.name.startswith("pending-evict-"):
            stop("rollback-source")
        return result

    def restore(saved, original):
        restored = rename_back(saved, original)
        if saved.name == "source":
            stop("rollback-source")
        return restored

    def remove(path, *args, **kwargs):
        if Path(path).name.startswith("evict-"):
            stop("before-delete")
            if stop_at == "during-delete":
                (Path(path) / "source" / "mezz.mp4").unlink()
                stop("during-delete")
        return rmtree(path, *args, **kwargs)

    def check(*_):
        if not cache.root(CACHE_ID).exists():
            stop("detached-and-synced")
            return stop_at != "rollback-source"
        return True

    def web(_):
        response = io.BytesIO(original)
        response.status = 200
        response.headers = {"Content-Length": str(len(original))}
        return response

    with (patch.object(Path, "rename", move), patch.object(shutil, "rmtree", remove),
          patch.object(source_cache, "_rename_back", restore, create=True),
          patch.object(store, "eviction_eligible", side_effect=check),
          patch.object(cache, "facts", return_value=facts), patch.object(cache, "_web", side_effect=web)):
        raise AssertionError(cache.evict(VIDEO, CACHE_ID, facts))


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
        self.facts = {"liveKey": KEY, "currentHls": {"revisionId": REVISION, "identity": "1" * 64,
                      "databaseId": "12345678-1234-1234-1234-123456789012",
                      "generation": 1, "publicationEpoch": 1, "policyEpoch": 1, "ownerId": "owner",
                      "sourceId": json.dumps({"key": KEY, "sha256": self.sha})}, "oldKeys": [],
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
        if hasattr(self.app.store, "eviction_eligible"):
            proof = patch.object(self.app.store, "eviction_eligible", self.eviction_eligible)
        else:
            proof = patch.object(self.app.store, "eviction_fence", self.eviction_fence, create=True)
        self.addCleanup(proof.stop)
        proof.start()
        mode = patch.dict(os.environ, {"ORIGIN_SOURCE_CACHE_EVICTION": "delete"})
        self.addCleanup(mode.stop)
        mode.start()
        self.age(self.directory)
        return cache

    @contextmanager
    def eviction_fence(self, video_id, expected, duplicate_key):
        yield self.eviction_eligible(video_id, expected, duplicate_key)

    def eviction_eligible(self, video_id, expected, duplicate_key):
        publication = self.app.store.publication(video_id)
        return (expected == self.facts and
                (publication is None or publication.current_revision_id == expected["currentHls"]["revisionId"]))

    def mysql_proof(self, pool):
        store = MySQLPublication("mysql://unused", pool)
        method = "eviction_eligible" if hasattr(store, "eviction_eligible") else "eviction_fence"
        return patch.object(self.app.store, method, getattr(store, method))

    def mysql_row(self):
        current = self.facts["currentHls"]
        return (None if current is None else {**current, "liveKey": KEY, "sha256": self.sha,
                                              "a1Digest": self.a1, "durableMezz": json.dumps(self.facts["mezz"])})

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

    def export_fixture(self):
        parts = (self.a1, self.sha, "a" * 64, "b" * 64)
        download = self.app.cache.joinpath("ns", *parts, "download.mp4")
        download.parent.mkdir(parents=True)
        download.write_bytes(self.original)
        bind = lib_origin.sidecar_path(download)
        bind.write_text(json.dumps({"namespace": "/".join(parts), "size": len(self.original), "sha256": self.sha}))
        self.facts["download"] = {**pin(self.original, "download.mp4"), "namespace": "/".join(parts)}
        self.age(self.app.cache / "ns" / self.a1)
        return download, bind

    def kill_eviction(self, cache_dir, step):
        # The child stands in for the only origin process; this test process must not hold the source open
        # (eviction skips files any visible process holds).
        lib_origin.close_source()
        script = "import sys; from test_source_cache import evict_until_killed; evict_until_killed(*sys.argv[1:])"
        with subprocess.Popen([sys.executable, "-c", script, str(cache_dir), str(self.objects),
                               json.dumps(self.facts), step], cwd=Path(__file__).parent,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
            try:
                ready, _, _ = select.select([child.stdout], [], [], 30)
                checkpoint = child.stdout.readline().decode().strip() if ready else ""
            finally:
                child.kill()
                _, stderr = child.communicate(timeout=10)
            self.assertEqual(checkpoint, step, stderr.decode())
            self.assertEqual(child.returncode, -signal.SIGKILL, stderr.decode())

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

    def test_keeps_file_held_by_another_process(self):
        self.setup_cache()
        path = self.directory / "original.mp4"
        holders = {
            "open": "f = open(sys.argv[1], 'rb')",
            "mapped": "import mmap; g = open(sys.argv[1], 'rb'); f = mmap.mmap(g.fileno(), 0, access=mmap.ACCESS_READ, trackfd=False); g.close()",
            "thread-own-fd-table": (
                "import ctypes, os, threading\n"
                "libc = ctypes.CDLL(None, use_errno=True)\n"
                "held = threading.Event()\n"
                "def hold():\n"
                "    global f\n"
                "    try:\n"
                "        assert libc.syscall(436, 1 << 30, (1 << 30) + 1, 2) == 0\n"
                "        f = open(sys.argv[1], 'rb')\n"
                "    except BaseException:\n"
                "        print('failed', flush=True); os._exit(1)\n"
                "    held.set()\n"
                "    time.sleep(60)\n"
                "threading.Thread(target=hold, daemon=True).start()\n"
                "held.wait(30)"),
        }
        for kind, hold in holders.items():
            with self.subTest(kind):
                child = subprocess.Popen(
                    [sys.executable, "-c", f"import sys, time\n{hold}\nprint('held', flush=True)\ntime.sleep(60)", str(path)],
                    stdout=subprocess.PIPE, text=True)
                try:
                    ready, _, _ = select.select([child.stdout], [], [], 30)
                    self.assertEqual(child.stdout.readline().strip() if ready else "timeout", "held")
                    self.assertEqual(self.evict(), "open-mapped-or-locked")
                    self.assertTrue(path.is_file())
                finally:
                    child.kill()
                    child.wait()
                    child.stdout.close()

    def test_holder_found_after_detach_rolls_back(self):
        self.setup_cache()
        inode = self.directory.stat().st_ino
        scans = iter([False, True])
        with patch.object(source_cache, "_open_or_mapped", side_effect=lambda *_: next(scans)):
            self.assertEqual(self.evict(), "open-mapped-or-locked")
        self.assertEqual(self.directory.stat().st_ino, inode)
        self.assertTrue((self.directory / "mezz.mp4").is_file())
        work = self.app.cache / "source-cache-work"
        self.assertEqual([p.name for p in work.iterdir()] if work.is_dir() else [], [])

    def test_busy_scan_past_the_deadline_counts_as_busy(self):
        path = self.app.cache / "probe.bin"
        path.write_bytes(b"x")
        info = path.stat()
        files = {"probe": (info.st_dev, info.st_ino)}
        # Only this process, so the result does not depend on which other processes the runner may read.
        real_scandir = os.scandir

        def only_self(target):
            if str(target) == "/proc":
                class One:
                    def __enter__(self):
                        return iter([type("E", (), {"name": str(os.getpid()), "path": f"/proc/{os.getpid()}"})()])

                    def __exit__(self, *exc):
                        return False

                return One()
            return real_scandir(target)

        with patch("os.scandir", side_effect=only_self):
            self.assertFalse(source_cache._open_or_mapped(files, time.monotonic() + 60))
            self.assertTrue(source_cache._open_or_mapped(files, time.monotonic() - 1))

    def test_abandoned_restore_temps_are_removed_but_registered_restores_are_kept(self):
        cache = self.app.source_cache
        work = self.app.cache / "source-cache-work"
        work.mkdir(mode=0o700, exist_ok=True)

        def temps():
            for name in ("restore-a", "restore-live", "prove-b"):
                (work / name).mkdir(exist_ok=True)
                (work / name / "mezz.mp4").write_bytes(b"x")

        temps()
        cache.restoring.add("restore-live")
        with cache.restore_slot:
            # Cleanup does not need restore_slot, so a held slot does not stop it (and it never takes the slot).
            cache.recover()
        self.assertFalse((work / "restore-a").exists())
        self.assertTrue((work / "restore-live").is_dir())
        self.assertTrue((work / "prove-b").is_dir())
        cache.restoring.discard("restore-live")
        temps()
        cache.recover(startup=True)
        self.assertEqual(sorted(p.name for p in work.iterdir() if p.name.startswith(("restore-", "prove-"))), [])
        self.assertTrue(cache.restore_slot.acquire(blocking=False))
        cache.restore_slot.release()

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

    def test_keeps_download_export_without_its_own_receipt(self):
        self.setup_cache()
        namespace = self.app.cache / "ns" / self.a1
        download = namespace / self.sha / ("a" * 64) / ("b" * 64) / "download.mp4"
        download.parent.mkdir(parents=True)
        download.write_bytes(self.original)
        bind = {"namespace": download.parent.relative_to(self.app.cache / "ns").as_posix(),
                "size": len(self.original), "sha256": self.sha}
        download.with_name("download.mp4.bind.json").write_text(json.dumps(bind))
        self.age(namespace)
        for proof in (None, {**bind, "versionId": "pinned-other", "sha256": "0" * 64},
                      {**bind, "versionId": "pinned-other", "namespace": bind["namespace"][:-1] + "c"}):
            if proof is not None:
                self.facts["download"] = proof
            self.assertEqual(self.evict(), "download-unproven", proof)
            self.assertEqual(download.read_bytes(), self.original)
            self.assertTrue(self.directory.is_dir())

    def test_keeps_whole_source_with_unknown_member(self):
        self.setup_cache()
        unknown = self.directory / "another-recording.mp4"
        unknown.write_bytes(self.original)
        self.assertEqual(self.evict(), "unknown-source-member")
        self.assertEqual(unknown.read_bytes(), self.original)
        self.assertTrue((self.directory / "mezz.mp4").is_file())

    def test_sweep_keeps_trash_detached_without_member_proof(self):
        cache = self.setup_cache()
        self.age(self.directory, NOW)
        trash = self.app.cache / "source-cache-work" / "evict-old-proof"
        trash.mkdir(parents=True)
        unproven = trash / "0"
        unproven.write_bytes(self.original)
        cache.sweep()
        self.assertTrue(unproven.is_file())
        self.assertEqual(unproven.read_bytes(), self.original)

    def test_keeps_upload_twin_with_different_bundle_member(self):
        cache = self.setup_cache()
        old = f"owner/{VIDEO}/result.mp4"
        self.facts["oldKeys"] = [old]
        old_id = hashlib.sha256(old.encode()).hexdigest()[:32]
        duplicate = self.directory.with_name(old_id)
        shutil.copytree(self.directory, duplicate)
        for name in ("mezz.prep.json", "mezz.frames.json", "mezz.keyframes.json", "mezz.source-bind.json"):
            sidecar = duplicate / name
            sidecar.write_bytes(self.files[name] + b"\n")
            self.assertEqual(cache.evict(VIDEO, old_id, self.facts)[0], "receipt-mismatch", name)
            self.assertEqual(sidecar.read_bytes(), self.files[name] + b"\n")
            sidecar.write_bytes(self.files[name])

    def test_keeps_unreproducible_packet_index(self):
        self.setup_cache()
        original = self.directory / "original.mp4"
        index = lib_audio.index_path(original)
        index.write_bytes(index.read_bytes() + b"unknown bytes")
        prep = lib_audio.index_prep_path(original)
        record = json.loads(prep.read_text())
        record["index_sha256"] = hashlib.sha256(index.read_bytes()).hexdigest()
        prep.write_text(json.dumps(record))
        self.assertEqual(self.evict(), "audio-index-not-reproducible")
        self.assertTrue(index.is_file())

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
        disk_sync = source_cache._sync
        delete_seen = []
        original = self.directory / "original.mp4"
        decode = lib_audio.TIMESTAMPED_PCM
        lib_audio.prepare_presentation(original, decode=decode, video_duration=Fraction(2))
        timestamped = (lib_audio.presentation_pcm_path(original, decode),
                       lib_audio.presentation_meta_path(original, decode))
        audio_index = lib_audio.index_path(original).read_bytes()
        records = {path: json.loads(path.read_text()) for path in (
            lib_audio.index_prep_path(original), lib_audio.presentation_meta_path(original),
            original.with_name("original.fingerprint.json"),
        )}

        def observe(path, *args, **kwargs):
            if Path(path).name.startswith("evict-"):
                self.assertTrue((path / "source" / "mezz.mp4").exists())
                self.assertFalse(self.directory.exists())
                lock = self.app._source_prepare_lock(CACHE_ID)
                self.assertTrue(lock.acquire(blocking=False))
                lock.release()
                delete_seen.append(self.prepare()[0])
            return disk_delete(path, *args, **kwargs)

        def unlocked_sync(path):
            for key in (CACHE_ID, f"a1:{self.a1}", f"use:{CACHE_ID}", f"video-use:{VIDEO}"):
                self.assertFalse(self.app._source_prepare_lock(key).locked(), path)
            disk_sync(path)

        with (
            patch("source_cache.shutil.rmtree", side_effect=observe),
            patch("source_cache._sync", side_effect=unlocked_sync),
        ):
            self.assertEqual(self.evict(), "evicted")
        self.assertEqual(delete_seen, [200])
        for name, data in self.files.items():
            self.assertEqual((self.directory / name).read_bytes(), data, name)
        self.assertEqual(lib_audio.presentation_pcm_path(self.directory / "original.mp4").read_bytes(), self.pcm)
        self.assertFalse(any(path.exists() for path in timestamped))
        self.assertEqual(lib_audio.index_path(original).read_bytes(), audio_index)
        for path, record in records.items():
            self.assertEqual(json.loads(path.read_text()), record)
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

    def test_restore_teardown_failure_still_frees_slot_and_registration(self):
        cache = self.setup_cache()
        self.assertEqual(self.evict(), "evicted")
        real_drop = lib_audio.drop_source_cache
        calls = []

        def failing_drop(path):
            calls.append(path)
            if path.name.startswith("restore-"):
                raise MemoryError("teardown")
            return real_drop(path)

        with patch.object(lib_audio, "drop_source_cache", side_effect=failing_drop):
            try:
                cache.restore(VIDEO, CACHE_ID)
            except MemoryError:
                pass
        self.assertTrue(any(p.name.startswith("restore-") for p in calls))
        self.assertEqual(cache.restoring, set())
        self.assertTrue(cache.restore_slot.acquire(blocking=False))
        cache.restore_slot.release()

    def test_busy_scan_stops_inside_a_process_at_the_deadline(self):
        path = self.app.cache / "probe.bin"
        path.write_bytes(b"x")
        info = path.stat()
        inodes = {(os.major(info.st_dev), os.minor(info.st_dev), info.st_ino)}
        self.assertFalse(source_cache._process_holds(Path("/proc/self"), inodes, lambda: False))
        self.assertTrue(source_cache._process_holds(Path("/proc/self"), inodes, lambda: True))

    def test_busy_scan_streams_descriptor_tables_and_stops_at_the_deadline(self):
        path = self.app.cache / "probe.bin"
        path.write_bytes(b"x")
        info = path.stat()
        inodes = {(os.major(info.st_dev), os.minor(info.st_dev), info.st_ino)}
        extra = [open(os.devnull, "rb") for _ in range(300)]
        real_scandir = os.scandir
        yielded = []

        class Counting:
            def __init__(self, target):
                self.inner = real_scandir(target)
                self.fd_table = str(target).endswith("/fd")

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.inner.close()

            def __iter__(self):
                for entry in self.inner:
                    if self.fd_table:
                        yielded.append(entry.name)
                    yield entry

            def close(self):
                self.inner.close()

        checks = iter([False, False, False])
        real_path_open = Path.open
        maps_opened = []

        def tracking_open(self_path, *args, **kwargs):
            if self_path.name == "maps":
                maps_opened.append(self_path)
            return real_path_open(self_path, *args, **kwargs)

        try:
            with patch("os.scandir", side_effect=Counting), patch.object(Path, "open", tracking_open):
                self.assertTrue(source_cache._process_holds(Path("/proc/self"), inodes, lambda: next(checks, True)))
        finally:
            for f in extra:
                f.close()
        # The deadline stopped the descriptor scan itself: some descriptors were read, not all, and maps never began.
        self.assertGreater(len(yielded), 0)
        self.assertLess(len(yielded), 50)
        self.assertEqual(maps_opened, [])

    def test_wrong_pcm_digest_refuses_publication(self):
        cache = self.setup_cache()
        self.assertEqual(self.evict(), "evicted")
        marker = cache.marker(CACHE_ID)
        data = json.loads(marker.read_text())
        data["pcm"]["pcm_sha256"] = "0" * 64
        marker.write_text(json.dumps(data))
        self.assertEqual(self.prepare()[0], 503)
        self.assertFalse(self.directory.exists())

    def test_missing_or_wrong_packet_index_digest_refuses_publication(self):
        cache = self.setup_cache()
        self.assertEqual(self.evict(), "evicted")
        marker = cache.marker(CACHE_ID)
        data = json.loads(marker.read_text())
        audio_index = data.pop("audioIndex")
        marker.write_text(json.dumps(data))
        self.assertEqual(self.prepare()[0], 503)
        self.assertFalse(self.directory.exists())
        data["audioIndex"] = {**audio_index, "index_sha256": "0" * 64}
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

    def test_keeps_source_when_publication_changes_at_final_local_snapshot(self):
        cache = self.setup_cache()
        pub = PublicationRow(VIDEO, REVISION, 1, 1, 1, 1)
        self.app.store.put_publication(pub)
        original_facts = copy.deepcopy(self.facts)
        snapshot = source_cache._snapshot
        pool = MagicMock()
        connection = pool.acquire.return_value
        cursor = connection.cursor.return_value.__enter__.return_value
        cursor.fetchone.side_effect = self.mysql_row
        for change in (None, "identity", "databaseId"):
            observations = 0

            def snapshot_then_change(root):
                nonlocal observations
                result = snapshot(root)
                observations += 1
                if observations == 2:
                    if change is None:
                        self.app.store.put_publication(replace(pub, current_revision_id="unverified"))
                        self.facts["currentHls"] = None
                    else:
                        self.facts["currentHls"][change] = "changed"
                return result

            pool.reset_mock()
            with (
                patch("source_cache._snapshot", side_effect=snapshot_then_change),
                patch.object(cache, "facts", return_value=original_facts),
                self.mysql_proof(pool),
            ):
                self.assertEqual(self.app.source_cache.evict(VIDEO, CACHE_ID, original_facts)[0], "eligibility-changed")
            self.assertEqual(cursor.fetchone.call_count, 2)
            connection.begin.assert_not_called()
            connection.rollback.assert_not_called()
            self.assertTrue(self.directory.is_dir())
            self.app.store.put_publication(pub)
            self.facts = copy.deepcopy(original_facts)

    def requests_during_eviction(self, entered, resume, method, path, payload=None):
        self.app.max_inflight = 8
        httpd = server.serve(self.app, "127.0.0.1", 0)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)

        def request(method, path, payload=None):
            body = json.dumps(payload).encode() if payload is not None else b""
            token = service_auth.sign_request(SERVICE, method, path, body, now=NOW)
            connection = http.client.HTTPConnection("127.0.0.1", httpd.server_port, timeout=12)
            try:
                connection.request(method, path, body, {server.SERVICE_HEADER: token})
                response = connection.getresponse()
                return response.status, response.read()
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=9) as threads:
            sweep = threads.submit(self.evict)
            try:
                self.assertTrue(entered.wait(10))
                requests = [threads.submit(request, method, path, payload) for _ in range(8)]
                _, pending = wait(requests, timeout=4)
                health = request("GET", "/health")
            finally:
                resume.set()
            return len(pending), health, [job.result() for job in requests], sweep.result()

    def test_prepare_and_health_complete_during_eviction_pool_stall(self):
        self.setup_cache()
        entered, resume = threading.Event(), threading.Event()
        pool = MagicMock()

        def stalled():
            entered.set()
            self.assertTrue(resume.wait(12))
            return pool.acquire.return_value

        pool.acquire.side_effect = stalled
        pool.acquire.return_value.cursor.return_value.__enter__.return_value.fetchone.return_value = None
        with patch.dict(os.environ, {"ORIGIN_SOURCE_CACHE_EVICTION": "report"}), self.mysql_proof(pool):
            pending, health, requests, decision = self.requests_during_eviction(
                entered, resume, "POST", f"/internal/sources/{VIDEO}/prepare",
                {"sourceId": CACHE_ID, "sourceKey": KEY},
            )
        self.assertEqual((pending, health[0]), (0, 200), health[1])
        self.assertEqual([status for status, _ in requests], [200] * 8)
        self.assertIn(decision, {"eligibility-changed", "source-changed"})
        self.assertTrue(self.directory.is_dir())

    def test_warm_hls_and_health_complete_during_eviction_receipt_stall(self):
        cache = self.setup_cache()
        ranges = [{"start": 0, "end": 2}]
        origin = self.app._origin_for(VIDEO, CACHE_ID, ranges)
        expected = origin.ensure_init()
        self.app.store.put_revision(RevisionRow(REVISION, VIDEO, "intent", CACHE_ID, 1, "CURRENT"))
        self.app.store.put_publication(PublicationRow(VIDEO, REVISION, 1, 1, 1, 1))
        self.app._persist_ranges(REVISION, ranges)
        server._write_namespace(self.app.cache, REVISION, origin.rev)
        del origin
        self.age(self.directory)
        entered, resume = threading.Event(), threading.Event()
        record = source_cache._record

        def paused(path, *args, **kwargs):
            if path == cache.marker(CACHE_ID):
                entered.set()
                self.assertTrue(resume.wait(12))
            return record(path, *args, **kwargs)

        with patch("source_cache._record", side_effect=paused):
            pending, health, requests, decision = self.requests_during_eviction(
                entered, resume, "GET", f"/internal/revisions/{REVISION}/artifact/init.mp4",
            )
        self.assertEqual((pending, health[0]), (0, 200), health[1])
        self.assertEqual(requests, [(200, expected)] * 8)
        self.assertIn(decision, {"source-changed", "in-flight"})
        self.assertTrue(self.directory.is_dir())

    def test_keeps_same_directory_after_session_loss_and_publication_change(self):
        cache = self.setup_cache()
        original_facts = copy.deepcopy(self.facts)
        inode = self.directory.stat().st_ino
        pool = MagicMock()
        first, fresh = MagicMock(), MagicMock()
        pool.acquire.side_effect = [first, fresh]
        first.cursor.return_value.__enter__.return_value.fetchone.side_effect = self.mysql_row
        fresh.cursor.return_value.__enter__.return_value.fetchone.side_effect = self.mysql_row
        record = source_cache._record

        def publication_changes(path, *args, **kwargs):
            record(path, *args, **kwargs)
            if path == cache.marker(CACHE_ID):
                first.rollback.side_effect = OSError("database session dropped")
                self.facts["currentHls"] = None
                self.app.store.put_publication(PublicationRow(VIDEO, "unverified", 2, 2, 1, 2))
                self.assertEqual(self.directory.stat().st_ino, inode)

        with (
            self.mysql_proof(pool),
            patch("source_cache._record", side_effect=publication_changes),
            patch.object(cache, "facts", return_value=original_facts),
        ):
            try:
                reason, _ = cache.evict(VIDEO, CACHE_ID, original_facts)
            except OSError:
                reason = "connection-lost"
        self.assertTrue(self.directory.is_dir(), reason)
        self.assertEqual(reason, "eligibility-changed")
        self.assertEqual(self.directory.stat().st_ino, inode)
        fresh.cursor.return_value.__enter__.return_value.fetchone.assert_called_once()
        pool.release.assert_any_call(first)
        self.assertEqual({name: (self.directory / name).read_bytes() for name in self.files}, self.files)

    def test_post_rename_read_failure_restores_source_and_exports(self):
        cache = self.setup_cache()
        download, bind = self.export_fixture()
        inode = self.directory.stat().st_ino
        detached_exports = []

        def check(_):
            if self.directory.exists():
                return self.facts
            detached_exports.append((download.exists(), bind.exists()))
            raise OSError("fresh eligibility read failed")

        with patch.object(cache, "facts", side_effect=check):
            self.assertEqual(self.evict(), "eligibility-unavailable")
        self.assertEqual(detached_exports, [(False, False)])
        self.assertEqual(self.directory.stat().st_ino, inode)
        self.assertEqual(download.read_bytes(), self.original)
        self.assertTrue(bind.is_file())
        self.assertFalse(list((self.app.cache / "source-cache-work").iterdir()))

    def test_startup_recovers_after_sigkill_at_detach_and_commit_steps(self):
        self.setup_cache()
        download, bind = self.export_fixture()
        steps = {"before-first-rename": False, "moved-source": False, "moved-0": False, "moved-1": False,
                 "detached-and-synced": False, "rollback-source": False, "before-commit": False, "marked-committed": True,
                 "before-delete": True, "during-delete": True}
        with tempfile.TemporaryDirectory() as isolated:
            for step, committed in steps.items():
                with self.subTest(step=step):
                    restart_dir = Path(isolated) / step
                    shutil.copytree(self.app.cache, restart_dir)
                    root, mp4, sidecar = [restart_dir / path.relative_to(self.app.cache)
                                          for path in (self.directory, download, bind)]
                    inodes = [path.stat().st_ino for path in (root, mp4, sidecar)]
                    self.kill_eviction(restart_dir, step)
                    self.app.store.put_publication(PublicationRow(VIDEO, "unverified", 2, 2, 1, 2))
                    with patch.dict(os.environ, {"ORIGIN_SOURCE_CACHE_EVICTION": "off"}):
                        restarted = server.OriginApp(self.app.store, LocalObjectStore(self.objects), restart_dir,
                                                     b"g" * 32, SERVICE, now=lambda: NOW)
                    with (patch.object(self, "app", restarted),
                          patch.object(restarted.source_cache, "_web", side_effect=OSError("pinned reader offline"))):
                        status, body, _, _ = self.prepare()
                    if committed:
                        self.assertEqual(status, 503, body)
                        self.assertIn(b"source_cache_restore_unavailable", body)
                        self.assertFalse(any(path.exists() for path in (root, mp4, sidecar)))
                    else:
                        self.assertEqual(status, 200, body)
                        self.assertTrue(all(path.exists() for path in (root, mp4, sidecar)))
                        self.assertEqual([path.stat().st_ino for path in (root, mp4, sidecar)], inodes)
                        self.assertEqual((root / "mezz.mp4").read_bytes(), self.files["mezz.mp4"])
                        self.assertEqual(mp4.read_bytes(), self.original)
                        self.assertEqual(sidecar.read_bytes(), bind.read_bytes())
                    self.assertFalse(list((restart_dir / "source-cache-work").iterdir()))

    def test_sweep_recovers_uncommitted_exports_without_replacing_recreated_paths(self):
        cache = self.setup_cache()
        download, bind = self.export_fixture()
        inode = self.directory.stat().st_ino
        export_inode = download.stat().st_ino
        self.kill_eviction(self.app.cache, "detached-and-synced")
        self.directory.mkdir()
        self.age(self.directory, NOW)
        replacement = self.directory.stat().st_ino
        download.write_bytes(b"new download")
        with patch.object(cache, "facts", return_value={}):
            cache.sweep()
        retained, = (self.app.cache / "source-cache-work").iterdir()
        self.assertEqual(self.directory.stat().st_ino, replacement)
        self.assertEqual((retained / "source").stat().st_ino, inode)
        self.assertEqual(download.read_bytes(), b"new download")
        self.assertEqual((retained / "0").stat().st_ino, export_inode)
        self.assertTrue(bind.is_file())

    def test_revision_prepare_after_final_writer_read_keeps_detached_source(self):
        cache = self.setup_cache()
        inode = self.directory.stat().st_ino
        next_revision = "nextrevision01"
        pub = PublicationRow(VIDEO, REVISION, 1, 1, 1, 1)
        self.app.store.put_publication(pub)
        self.app.store.put_revision(RevisionRow(next_revision, VIDEO, "intent", CACHE_ID, 2, "PREPARING"))
        entered, resume = threading.Event(), threading.Event()

        def verify(*args):
            eligible = self.eviction_eligible(*args)
            if not self.directory.exists():
                entered.set()
                self.assertTrue(resume.wait(12))
            return eligible

        with (patch.object(self.app.store, "eviction_eligible", side_effect=verify),
              ThreadPoolExecutor(max_workers=1) as threads):
            sweep = threads.submit(self.evict)
            try:
                self.assertTrue(entered.wait(10))
                with patch.object(cache, "_web", side_effect=OSError("pinned reader offline")):
                    status, body, _, _ = self.request("POST", f"/internal/revisions/{next_revision}/prepare", {
                        "videoId": VIDEO, "sourceId": CACHE_ID, "keepRanges": [{"start": 0, "end": 2}],
                    })
                self.assertEqual(status, 503, body)
                self.assertIn(b"source_cache_restore_unavailable", body)
                self.app.store.put_publication(replace(pub, current_revision_id="unverified"))
            finally:
                resume.set()
            self.assertEqual(sweep.result(), "source-changed")
        self.assertEqual(self.directory.stat().st_ino, inode)
        self.assertEqual((self.directory / "mezz.mp4").read_bytes(), self.files["mezz.mp4"])

    def test_database_only_rollback_after_final_writer_read_keeps_local_hls(self):
        cache = self.setup_cache()
        inode = self.directory.stat().st_ino
        retained = "retainedrevision01"
        ranges = [{"start": 0, "end": 2}]
        origin = self.app._origin_for(VIDEO, CACHE_ID, ranges)
        expected = origin.ensure_init()
        self.app._persist_ranges(retained, ranges)
        server._write_namespace(self.app.cache, retained, origin.rev)
        del origin
        self.age(self.directory)
        self.app.store.put_revision(RevisionRow(retained, VIDEO, "retained", CACHE_ID, 1, "CURRENT"))
        self.app.store.put_publication(PublicationRow(VIDEO, REVISION, 2, 1, 1, 2))
        self.facts["currentHls"]["generation"] = 2

        def verify(*args):
            eligible = self.eviction_eligible(*args)
            if not self.directory.exists():
                self.assertTrue(eligible)
                self.app.store.put_publication(PublicationRow(VIDEO, retained, 2, 2, 2, 1))
            return eligible

        with patch.object(self.app.store, "eviction_eligible", side_effect=verify):
            self.assertEqual(self.evict(), "eligibility-changed")
        with patch.object(cache, "_web", side_effect=OSError("pinned reader offline")):
            status, body, _, _ = self.request("GET", f"/internal/revisions/{retained}/artifact/init.mp4")
        self.assertEqual((status, body), (200, expected))
        self.assertEqual(self.directory.stat().st_ino, inode)

    def test_final_sync_admits_requests_without_holding_export_or_source_locks(self):
        cache = self.setup_cache()
        self.export_fixture()
        work = self.app.cache / "source-cache-work"
        entered, resume = threading.Event(), threading.Event()
        sync_directory = source_cache._sync
        locks = [self.app._source_prepare_lock(key) for key in
                 (f"video-use:{VIDEO}", f"use:{CACHE_ID}", f"a1:{self.a1}")]
        observed = []

        def sync(path):
            if path == work and any(path.glob("evict-v*")):
                observed.extend(lock.locked() for lock in locks)
                entered.set()
                self.assertTrue(resume.wait(12))
            return sync_directory(path)

        def web(params):
            if not self.directory.is_dir():
                raise OSError("pinned reader offline")
            return self.web(params)

        with patch.object(source_cache, "_sync", side_effect=sync), patch.object(cache, "_web", side_effect=web):
            pending, health, requests, decision = self.requests_during_eviction(
                entered, resume, "POST", f"/internal/sources/{VIDEO}/prepare",
                {"sourceId": CACHE_ID, "sourceKey": KEY},
            )
        self.assertEqual((pending, health[0]), (0, 200), health[1])
        self.assertEqual(observed, [False, False, False])
        self.assertEqual([status for status, _ in requests], [503] * 8)
        self.assertEqual(decision, "evicted")

    def test_commit_connection_loss_leaves_journal_reversible(self):
        # The journal moves to the acknowledging name while the FOR SHARE fence is held; if MySQL then fails to
        # acknowledge the transaction, the members are restored from that journal and the source stays in place.
        self.setup_cache()
        inode = self.directory.stat().st_ino
        pool = MagicMock()
        connection = pool.acquire.return_value
        cursor = connection.cursor.return_value.__enter__.return_value
        cursor.fetchone.side_effect = self.mysql_row
        store = MySQLPublication("mysql://unused", pool)
        observed = []

        def lose_session():
            work = self.app.cache / "source-cache-work"
            observed.extend(path.name.startswith("acking-evict-v5-") for path in work.iterdir())
            observed.append(self.directory.exists())
            raise OSError("commit connection lost")

        connection.commit.side_effect = lose_session
        with patch.object(self.app.store, "eviction_commit", store.eviction_commit, create=True):
            self.assertEqual(self.evict(), "eligibility-unavailable")
        self.assertEqual(observed, [True, False])
        connection.rollback.assert_called_once()
        self.assertEqual(self.directory.stat().st_ino, inode)
        self.assertEqual(list((self.app.cache / "source-cache-work").iterdir()), [])

    def mysql_fence_store(self, on_commit):
        pool = MagicMock()
        connection = pool.acquire.return_value
        cursor = connection.cursor.return_value.__enter__.return_value
        cursor.fetchone.side_effect = self.mysql_row
        connection.commit.side_effect = on_commit
        return MySQLPublication("mysql://unused", pool)

    def test_publication_writer_cannot_commit_between_fence_and_promotion(self):
        # The journal must leave the pending name while the fence is held, and may take the committed name only
        # after MySQL acknowledges the fenced transaction.
        self.setup_cache()
        work = self.app.cache / "source-cache-work"
        at_commit = []
        store = self.mysql_fence_store(lambda: at_commit.extend(sorted(p.name.split("-")[0] for p in work.iterdir())))
        with patch.object(self.app.store, "eviction_commit", store.eviction_commit, create=True):
            self.assertEqual(self.evict(), "evicted")
        self.assertEqual(at_commit, ["acking"])
        self.assertFalse(self.directory.exists())

    def test_process_death_before_acknowledgement_is_recovered_not_deleted(self):
        # Death after the fenced rename but before MySQL acknowledges: startup recovery must restore the source,
        # never finish the deletion.
        self.setup_cache()
        inode = self.directory.stat().st_ino
        cache = self.app.source_cache

        class Died(BaseException):
            pass

        def die():
            raise Died()

        store = self.mysql_fence_store(die)
        with (patch.object(self.app.store, "eviction_commit", store.eviction_commit, create=True),
              patch.object(cache, "_rollback", lambda trash: None)):
            with self.assertRaises(Died):
                self.evict()
        work = self.app.cache / "source-cache-work"
        self.assertEqual([p.name.split("-")[0] for p in work.iterdir()], ["acking"])
        self.assertFalse(self.directory.exists())
        cache.recover()
        self.assertEqual(self.directory.stat().st_ino, inode)
        self.assertEqual(list(work.iterdir()), [])

    def test_legacy_journal_names_are_left_untouched(self):
        # Older journal names never ran against a production cache; recovery neither restores nor deletes them.
        self.setup_cache()
        work = self.app.cache / "source-cache-work"
        work.mkdir(exist_ok=True)
        names = ("evict-v3-a", "pending-evict-v4-b", "acking-evict-v4-c", "evict-v4-d")
        for name in names:
            (work / name).mkdir()
            (work / name / "marker").write_bytes(b"keep")
        with patch.dict(os.environ, {"ORIGIN_SOURCE_CACHE_EVICTION": "delete"}):
            self.app.source_cache.recover()
        self.assertEqual(sorted(p.name for p in work.iterdir()), sorted(names))
        self.assertTrue(all((work / name / "marker").read_bytes() == b"keep" for name in names))
        self.assertTrue(self.directory.exists())

    def test_failed_final_rename_leaves_journal_reversible(self):
        # If the acknowledged journal cannot take its committed name, the source is restored, not deleted.
        self.setup_cache()
        inode = self.directory.stat().st_ino
        store = self.mysql_fence_store(lambda: None)
        real_rename = Path.rename

        def rename(path, target):
            if Path(target).name.startswith("evict-v5-"):
                raise OSError("injected rename failure")
            return real_rename(path, target)

        with (patch.object(self.app.store, "eviction_commit", store.eviction_commit, create=True),
              patch.object(Path, "rename", rename)):
            with self.assertRaises(OSError):
                self.evict()
        self.assertEqual(self.directory.stat().st_ino, inode)
        self.assertEqual(list((self.app.cache / "source-cache-work").iterdir()), [])

    def test_signed_prepare_restores_during_post_rename_check(self):
        cache = self.setup_cache()
        entered, resume = threading.Event(), threading.Event()
        inode = self.directory.stat().st_ino

        def check(_):
            if not self.directory.exists():
                entered.set()
                self.assertTrue(resume.wait(12))
            return copy.deepcopy(self.facts)

        with patch.object(cache, "facts", side_effect=check), ThreadPoolExecutor(max_workers=1) as threads:
            sweep = threads.submit(cache.evict, VIDEO, CACHE_ID, copy.deepcopy(self.facts))
            try:
                self.assertTrue(entered.wait(10))
                self.assertFalse(self.directory.exists())
                with patch.object(cache, "fetch", wraps=cache.fetch) as fetch:
                    self.assertEqual(self.prepare()[0], 200)
                self.assertEqual([call.args[2] for call in fetch.call_args_list], ["original.mp4", *server.SOURCE_MEZZ_FILES])
                self.assertNotEqual(self.directory.stat().st_ino, inode)
                self.facts["currentHls"] = None
            finally:
                resume.set()
            self.assertEqual(sweep.result(), ("eligibility-changed", 0))
        cache.sweep()
        self.assertEqual({name: (self.directory / name).read_bytes() for name in self.files}, self.files)
        pending, = (self.app.cache / "source-cache-work").iterdir()
        self.assertEqual((pending / "source").stat().st_ino, inode)

    def test_keeps_silent_container_that_restore_cannot_regenerate(self):
        cache = self.setup_cache()
        video_only = self.objects / KEY
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(self.fixture),
                        "-an", "-c:v", "copy", str(video_only)], check=True, timeout=30)
        shutil.rmtree(self.directory)
        lib_audio.drop_source_cache(self.directory)
        self.original = video_only.read_bytes()
        self.sha = hashlib.sha256(self.original).hexdigest()
        self.app.store.put_source(SourceRow(VIDEO, KEY, self.sha, "PURGED"))
        status, body, _, _ = self.prepare()
        self.assertEqual(status, 200, body)
        self.a1 = json.loads(body)["a1Digest"]
        self.files = {name: (self.directory / name).read_bytes() for name in ("original.mp4", *server.SOURCE_MEZZ_FILES)}
        self.facts["original"] = pin(self.original, "original.mp4")
        self.facts["mezz"] = {"validation": "verified", "sha256": self.sha, "a1Digest": self.a1,
                              "files": {name: pin(self.files[name], name) for name in server.SOURCE_MEZZ_FILES}}
        audio = self.directory / f"silent-{self.sha[:32]}.m4a"
        original_silent = audio.read_bytes()
        changed = video_only.with_name("changed.m4a")
        subprocess.run(["ffmpeg", "-v", "error", "-i", str(audio), "-map", "0:a", "-c:a", "copy",
                        "-metadata", "title=legacy writer", str(changed)], check=True, timeout=30)
        changed.replace(audio)
        self.assertNotEqual(audio.read_bytes(), original_silent)
        lib_audio.drop_source_cache(self.directory)
        lib_audio.build_audio_index(audio)
        lib_audio.prepare_presentation(audio)
        self.age(self.directory)
        reason = cache.evict(VIDEO, CACHE_ID, self.facts)[0]
        kept = audio.is_file()
        self.assertEqual((reason, kept, self.prepare()[0]), ("silent-audio", True, 200))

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
        self.facts["download"] = {**pin(before, "download.mp4"), "namespace": namespace}
        self.assertEqual(self.evict(), "download-last-use")
        self.age(self.app.cache / "ns" / self.a1)
        unproven = self.app.cache / "ns" / self.a1 / self.sha / ("e" * 64) / ("f" * 64) / "download.mp4"
        unproven.parent.mkdir(parents=True)
        unproven.write_bytes(self.original)
        self.assertEqual(self.evict(), "download-unproven")
        self.assertTrue(unproven.is_file())
        unproven.unlink()
        self.assertEqual(self.evict(), "evicted")
        self.assertFalse((self.app.cache / "ns" / namespace / "download.mp4").exists())
        self.assertEqual(download(), before)

    def test_sweep_retires_upload_twin_by_same_rule(self):
        cache = self.setup_cache()
        old = f"owner/{VIDEO}/result.mp4"
        old_id = hashlib.sha256(old.encode()).hexdigest()[:32]
        duplicate = self.directory.with_name(old_id)
        shutil.copytree(self.directory, duplicate)
        self.facts["oldKeys"] = [old]
        self.age(self.directory, NOW)
        cache.sweep()
        self.assertTrue(self.directory.exists())
        self.assertFalse(duplicate.exists())

    def test_warm_internal_playback_and_download_with_busy_prepare_lock(self):
        self.setup_cache()
        ranges = [{"start": 0, "end": 2}]
        origin = self.app._origin_for(VIDEO, CACHE_ID, ranges)
        expected = origin.ensure_init()
        self.app.store.put_revision(RevisionRow(REVISION, VIDEO, "intent", CACHE_ID, 1, "CURRENT"))
        self.app.store.put_publication(PublicationRow(VIDEO, REVISION, 1, 1, 1, 1))
        self.app._persist_ranges(REVISION, ranges)
        server._write_namespace(self.app.cache, REVISION, origin.rev)
        download = f"/internal/revisions/{REVISION}/download"
        self.assertEqual(self.request("POST", download, {"automatic": True})[0], 202)
        self.app.drain_downloads()
        with patch.dict(os.environ, {"ORIGIN_SOURCE_CACHE_EVICTION": "off"}):
            with self.app._source_prepare_lock(CACHE_ID):
                status, body, _, _ = self.request("GET", f"/internal/revisions/{REVISION}/artifact/init.mp4")
                self.assertEqual(status, 200, body)
                self.assertEqual(body, expected)
                status, body, _, _ = self.request("GET", download)
                self.assertEqual(status, 200, body)
                body.close()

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
