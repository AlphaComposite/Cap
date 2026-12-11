"""Origin unit tests. Encode cases need ffmpeg and PyAV."""
from __future__ import annotations

import concurrent.futures
import hashlib
import json
import mmap
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import grant as grant_mod
import lib_audio
import lib_origin
import server
from publication import MemoryPublication, PublicationRow, RevisionRow, SourceRow, VideoRow
from server import OriginApp, drain_thumbnails, serve, _write_namespace
from service_auth import sign_request
import service_auth
from storage import LocalObjectStore, StorageError, assert_original_key

os.environ.setdefault("ORIGIN_DEBUG", "1")

GRANT = b"grant-secret-grant-secret-grant-01"
SERVICE = b"service-token-service-token-svc01"
VIDEO = "vidorigin01"
REV = "revorigin01"
SOURCE = "sourceid01"
FIXTURE_DIR = Path(os.environ["CAP_TEST_FIXTURE_DIR"]) if os.environ.get("CAP_TEST_FIXTURE_DIR") else None
ORACLE_RANGES = FIXTURE_DIR / "keep-ranges.json" if FIXTURE_DIR else None
ORACLE_TABLE = FIXTURE_DIR / "frame-table.json" if FIXTURE_DIR else None


def claims(now: int = 1_000, **overrides) -> dict:
    row = {
        "exp": now + 60,
        "grantId": "grant-origin-0001",
        "iat": now,
        "policyEpoch": 3,
        "publicationEpoch": 2,
        "revisionId": REV,
        "v": 1,
        "videoId": VIDEO,
    }
    row.update(overrides)
    return row


class PlanTests(unittest.TestCase):
    def test_vfr_15360_and_16000(self) -> None:
        for tb, step in ((15360, 512), (16000, 533)):
            ticks = []
            durs = []
            cursor = 0
            for _ in range(90):
                dur = step if len(ticks) % 5 else step + 40
                ticks.append(cursor)
                durs.append(dur)
                cursor += dur
            ranges = [{"start": 0.0, "end": 0.15}, {"start": 1.0, "end": 1.4}]
            keyframes = [{"index": 0, "pts": 0}, {"index": 30, "pts": ticks[30]}]
            segments = lib_origin.plan_segments(ranges, ticks, durs, tb, keyframes)
            self.assertLessEqual(segments[0].duration_ticks, tb)
            self.assertGreaterEqual(len(segments[0].frames), 2)
            self.assertEqual(lib_origin.duration_ticks(segments), sum(frame.dur for seg in segments for frame in seg.frames))
            for segment in segments:
                lib_origin.require_kept(segment.frames, ranges, tb)
                text = lib_origin.extinf(segment.duration_ticks, tb)
                self.assertEqual(round(float(text) * tb), segment.duration_ticks)
            playlist = lib_origin.playlist_text(segments, tb)
            self.assertIn("#EXT-X-ENDLIST", playlist)
            self.assertNotIn("EXT-X-DISCONTINUITY", playlist)

    def test_243_range_oracle(self) -> None:
        if ORACLE_RANGES is None or ORACLE_TABLE is None or not ORACLE_RANGES.is_file() or not ORACLE_TABLE.is_file():
            self.skipTest("frozen oracle fixtures are not on this host")
        ranges = json.loads(ORACLE_RANGES.read_text())
        table = json.loads(ORACLE_TABLE.read_text())
        self.assertEqual(len(ranges), 243)
        segments = lib_origin.plan_segments(ranges, table["pts_tick"], table["dur_tick"], 15360, None)
        frames = [frame for segment in segments for frame in segment.frames]
        self.assertEqual(len(frames), 22378)
        self.assertEqual(lib_origin.duration_ticks(segments), 11444224)
        self.assertEqual(lib_origin.join_count(segments), 242)
        self.assertAlmostEqual(11444224 / 15360, 745.0666666666667, places=9)
        for frame in frames:
            self.assertIsNotNone(lib_origin.range_index_for(frame.src_pts, ranges, 15360))

    def test_scout_hold_snaps_exclude_the_next_frame(self) -> None:
        if FIXTURE_DIR is None:
            self.skipTest("CAP_TEST_FIXTURE_DIR is unset")
        table_path = FIXTURE_DIR / "mezz.frames.json"
        if not table_path.is_file():
            self.skipTest("z9 frame table is not on this host")
        table = json.loads(table_path.read_text())
        ticks, durs, tb = table["pts_tick"], table["dur_tick"], 15360
        expected = {
            5.641: 88704,
            5.657: 88704,
            5.674: 88704,
            6.122: 95872,
            8.37: 129664,
            11.022: 170624,
            11.039: 170624,
            11.055: 170624,
        }
        self.assertEqual(lib_origin.max_hold_ticks(durs), 3200)
        for end, duration in expected.items():
            ranges = [{"start": 0.0, "end": end}]
            segments = lib_origin.plan_segments(ranges, ticks, durs, tb, None)
            self.assertEqual(lib_origin.duration_ticks(segments), duration)
            snap = lib_origin.range_snaps(ticks, durs, ranges, tb)[0]
            self.assertLess(snap["lastPts"] / tb, end)
            self.assertLessEqual(end, (snap["lastPts"] + snap["lastDur"]) / tb)
            lib_origin.require_kept(tuple(frame for segment in segments for frame in segment.frames), ranges, tb)
        extra = [{"start": 0.0, "end": 5.776}]
        self.assertEqual(lib_origin.duration_ticks(lib_origin.plan_segments(extra, ticks, durs, tb, None)), 90752)

    def test_source_end_ticks_is_final_frame_end(self) -> None:
        # cap-fzp.8.7.36: a range to the source tail keeps the final frame, so its
        # snap end equals source_end_ticks; a range stopping earlier does not.
        tb = 12000
        ticks = [0, 400, 1000, 1400]
        durs = [400, 600, 400, 100]
        self.assertEqual(lib_origin.source_end_ticks(ticks, durs), 1500)
        tail = lib_origin.range_snaps(ticks, durs, [{"start": 0.0, "end": 1600 / tb}], tb)[0]
        self.assertEqual(tail["lastPts"] + tail["lastDur"], 1500)
        short = lib_origin.range_snaps(ticks, durs, [{"start": 0.0, "end": 1300 / tb}], tb)[0]
        self.assertLess(short["lastPts"] + short["lastDur"], 1500)

    def test_removed_frame_refused(self) -> None:
        ranges = [{"start": 0.0, "end": 0.1}]
        frame = lib_origin.FrameRec(0, 15360, 512, 0, 0)
        with self.assertRaises(lib_origin.RemovedRangeError):
            lib_origin.require_kept((frame,), ranges, 15360)

    def test_gate_encode_options_and_old_hash(self) -> None:
        profile = lib_origin.Profile(15360, 1670, 1080)
        opts = lib_origin.jit_options()
        self.assertEqual(opts["bf"], "0")
        self.assertEqual(opts["crf"], "23")
        self.assertEqual(opts["preset"], "veryfast")
        self.assertEqual(opts["x264-params"], "scenecut=0:open-gop=0:b-adapt=0:repeat-headers=1")
        args = lib_origin.jit_args(profile)
        self.assertEqual(args[args.index("-crf") + 1], opts["crf"])
        self.assertIn("-fps_mode", args)
        self.assertEqual(args[args.index("-fps_mode") + 1], "passthrough")
        self.assertEqual(args[args.index("-enc_time_base:v") + 1], "1/15360")
        self.assertNotEqual(lib_origin.encoder_config_hash(profile), lib_origin.legacy_encoder_hash(profile))
        other = lib_origin.Profile(16000, 1920, 966)
        self.assertNotEqual(lib_origin.encoder_config_hash(profile), lib_origin.encoder_config_hash(other))

    def test_no_show_frames(self) -> None:
        for path in ROOT.glob("*.py"):
            text = path.read_text()
            self.assertNotIn("-show_frames", text, path.name)

    def test_audio_policy(self) -> None:
        self.assertEqual(lib_audio.audio_rate_policy(48000), "native")
        self.assertEqual(lib_audio.audio_rate_policy(16000), "resample")
        self.assertEqual(lib_audio.audio_rate_policy(44100), "resample")
        with self.assertRaises(lib_audio.AudioRejected):
            lib_audio.audio_rate_policy(7350)

    def test_aac_tfdt_offset_and_removed_sample(self) -> None:
        self.assertEqual(lib_audio.audio_tfdt(0, leading=True), 0)
        self.assertEqual(lib_audio.audio_tfdt(0), 1024)
        self.assertEqual(lib_audio.audio_tfdt(3), 3 * 1024 + 1024)
        ticks = [0, 512, 1024, 1536]
        durs = [512, 512, 512, 512]
        timeline = lib_audio.plan_timeline([{"start": 0.0, "end": 512 / 15360}], ticks, durs, 15360)
        removed = int(round(1024 / 15360 * 48000))
        self.assertIsNone(lib_audio.frame_span_index(timeline, removed))
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "out.aac"
            dest.write_bytes(b"sentinel")
            with self.assertRaises(lib_audio.RemovedRangeError):
                lib_audio.refuse_removed_sample(removed, timeline, dest)
            self.assertFalse(dest.exists())


class GrantTests(unittest.TestCase):
    def test_round_trip_and_rejects(self) -> None:
        token = grant_mod.mint(GRANT, claims())
        parsed = grant_mod.verify(GRANT, token, now=1010)
        self.assertEqual(parsed.video_id, VIDEO)
        with self.assertRaises(grant_mod.GrantError):
            grant_mod.verify(GRANT, token + "x", now=1010)
        with self.assertRaises(grant_mod.GrantError):
            grant_mod.verify(GRANT, token, now=1066)
        with self.assertRaises(grant_mod.GrantError):
            grant_mod.verify(b"other-secret-other-secret-other-01", token, now=1010)


class HttpTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.cache = Path(self.tmp.name) / "cache"
        self.objects = Path(self.tmp.name) / "objects"
        self.objects.mkdir()
        self.store = MemoryPublication()
        self.app = OriginApp(
            self.store,
            LocalObjectStore(self.objects),
            self.cache,
            GRANT,
            SERVICE,
            now=lambda: 1_000,
        )
        self.httpd = serve(self.app, "127.0.0.1", 0)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmp.cleanup()
        lib_origin.reset_process_state()

    def _req(self, path: str, method: str = "GET", headers=None, body: bytes | None = None):
        request = urllib.request.Request(self.base + path, data=body, method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, dict(response.headers), response.read()
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers), exc.read()

    def test_auth_matrix_and_no_source_route(self) -> None:
        token = grant_mod.mint(GRANT, claims())
        status, headers, _body = self._req(f"/media/{VIDEO}/r/{REV}/playlist.m3u8")
        self.assertEqual(status, 401)
        self.assertIn("no-store", headers.get("Cache-Control", headers.get("cache-control", "")))
        status, _, _ = self._req(f"/media/{VIDEO}/r/{REV}/playlist.m3u8?t={token}")
        self.assertEqual(status, 410)
        self.store.put_video(VideoRow(VIDEO, True, False, None))
        self.store.put_publication(PublicationRow(VIDEO, "otherrev01", 1, 2, 3))
        self.store.put_revision(RevisionRow(REV, VIDEO, "intent", SOURCE, 1, "CURRENT"))
        status, _, _ = self._req(f"/media/{VIDEO}/r/{REV}/playlist.m3u8?t={token}")
        self.assertEqual(status, 410)
        self.store.put_publication(PublicationRow(VIDEO, REV, 1, 9, 3))
        status, _, _ = self._req(f"/media/{VIDEO}/r/{REV}/playlist.m3u8?t={token}")
        self.assertEqual(status, 410)
        wrong = grant_mod.mint(GRANT, claims(videoId="othervid01"))
        self.store.put_publication(PublicationRow(VIDEO, REV, 1, 2, 3, current_generation=1))
        status, _, _ = self._req(f"/media/{VIDEO}/r/{REV}/playlist.m3u8?t={wrong}")
        self.assertEqual(status, 403)
        status, _, _ = self._req(f"/media/{VIDEO}/source/original.mp4?t={token}")
        self.assertEqual(status, 404)
        status, _, _ = self._req(f"/media/{VIDEO}/r/{REV}/result.mp4?t={token}")
        self.assertEqual(status, 404)
        status, headers, body = self._req(f"/media/{VIDEO}/r/{REV}/download.mp4?t={token}")
        self.assertEqual(status, 403)
        self.assertEqual(body, b"forbidden")
        self.assertIn("no-store", headers.get("Cache-Control", headers.get("cache-control", "")))
        status, _, _ = self._req("/internal/sources/vidorigin01/prepare", "POST", body=b"{}")
        self.assertEqual(status, 401)

    def test_epoch_changes_before_send(self) -> None:
        token = grant_mod.mint(GRANT, claims())
        self.store.put_video(VideoRow(VIDEO, True, False, None))
        self.store.put_publication(PublicationRow(VIDEO, REV, 1, 2, 3, current_generation=1))
        self.store.put_revision(RevisionRow(REV, VIDEO, "intent-not-ready", SOURCE, 1, "CURRENT"))

        def flip(_snap) -> None:
            self.store.put_publication(PublicationRow(VIDEO, REV, 1, 8, 3))

        self.app.before_send = flip
        status, _, _ = self._req(f"/media/{VIDEO}/r/{REV}/playlist.m3u8?t={token}")
        self.assertIn(status, {410, 500})

    def test_refuses_result_key(self) -> None:
        with self.assertRaises(StorageError):
            assert_original_key("owner/video/result.mp4")
        with self.assertRaises(StorageError):
            assert_original_key("https://s3.example/cap/original.mp4?X-Amz-Signature=abc")


class MediaTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cache = self.root / "cache"
        self.objects = self.root / "objects"
        self.objects.mkdir()
        self.store = MemoryPublication()
        self.app = OriginApp(self.store, LocalObjectStore(self.objects), self.cache, GRANT, SERVICE, now=lambda: 1_000)
        self.httpd = serve(self.app, "127.0.0.1", 0)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        lib_origin.reset_process_state()
        lib_audio.reset_aac_pool()
        self.tmp.cleanup()

    def _req(self, path: str, method: str = "GET", headers=None, body: bytes | None = None):
        request = urllib.request.Request(self.base + path, data=body, method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, dict(response.headers), response.read()
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers), exc.read()

    def _write_source_at(self, key: str, timescale: int, audio_rate: int, duration: float = 1.2) -> str:
        dest = self.objects / key
        dest.parent.mkdir(parents=True, exist_ok=True)
        encoded = self.root / "encoded.mp4"
        cmd = [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", f"testsrc=size=320x180:rate=30:duration={duration}",
            "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate={audio_rate}:duration={duration}",
            "-c:v", "libx264", "-bf", "2", "-g", "60", "-pix_fmt", "yuv420p",
            "-video_track_timescale", str(timescale),
            "-c:a", "aac", "-ar", str(audio_rate), "-ac", "1",
            "-shortest", str(encoded),
        ]
        result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
        if result.returncode:
            self.fail(result.stderr.decode()[-400:])
        dest.write_bytes(encoded.read_bytes())
        return key

    def _write_source(self, timescale: int, audio_rate: int, duration: float = 1.2) -> str:
        return self._write_source_at(
            f"owner/{VIDEO}/source/original.mp4",
            timescale,
            audio_rate,
            duration,
        )

    def _service(self, method: str, path: str, body: bytes = b"") -> dict[str, str]:
        return {
            "x-cap-origin-service": sign_request(SERVICE, method, path, body, now=1_000),
            "Content-Type": "application/json",
        }

    def _prepare(self, key: str) -> dict:
        if self.store.source(VIDEO) is None:
            self.store.put_source(SourceRow(VIDEO, key, "0" * 64, "LIVE"))
        body = json.dumps({"sourceId": SOURCE, "sourceKey": key}).encode()
        path = f"/internal/sources/{VIDEO}/prepare"
        status, _, payload = self._req(
            path,
            "POST",
            self._service("POST", path, body),
            body,
        )
        self.assertEqual(status, 200, payload)
        return json.loads(payload)

    def _publish_segment(self, key: str, source_sha: str):
        self.store.put_source(SourceRow(VIDEO, key, source_sha, "LIVE"))
        self.store.put_video(VideoRow(VIDEO, True, False, "cap"))
        self.store.put_revision(RevisionRow(REV, VIDEO, "intent", SOURCE, 1, "CURRENT"))
        self.store.put_publication(PublicationRow(VIDEO, REV, 1, 2, 3, current_generation=1))
        ranges = [{"start": 0.0, "end": 0.8}]
        origin = self.app._origin_for(VIDEO, SOURCE, ranges)
        _write_namespace(self.cache, REV, origin.rev)
        self.app._persist_ranges(REV, ranges)
        token = grant_mod.mint(GRANT, claims())
        return origin, f"/media/{VIDEO}/r/{REV}/seg/0.m4s?t={token}"

    def _discard_segment(self, origin: lib_origin.Origin) -> None:
        segment = origin.segment_path(0)
        segment.unlink()
        lib_origin.sidecar_path(segment).unlink()

    def _sweep_stale_pcm(self, original: Path) -> None:
        stale = time.time() - 8 * 86400
        self._set_pcm_last_use(lib_audio.presentation_pcm_path(original), stale)
        getattr(self.app, "sweep_disk_cache", lambda: None)()

    def _set_pcm_last_use(self, pcm: Path, used: float) -> None:
        marker = pcm.with_suffix(".ppcm.used")
        os.utime(marker if marker.exists() else pcm, (used, used))

    def _resident_pcm_segment_miss(self):
        key = self._write_source(15360, 48000)
        prepared = self._prepare(key)
        origin, url = self._publish_segment(key, prepared["sha256"])
        self.assertEqual(self._req(url)[0], 200)
        drain_thumbnails()
        self._discard_segment(origin)
        return origin, url, key, prepared["sha256"]

    def _segments_while_held(self, pool, url, count, requesting_pcm):
        segments = [pool.submit(self._req, url) for _ in range(count)]
        self.assertTrue(requesting_pcm.wait(4))
        done, pending = concurrent.futures.wait(segments, timeout=3)
        return segments, ([future.result()[0] for future in done], len(pending), self._req("/health")[0])

    def test_sweep_probe_does_not_consume_playback_admission(self) -> None:
        origin, url, _, _ = self._resident_pcm_segment_miss()
        pcm = lib_audio.presentation_pcm_path(origin.audio_source)
        stale = time.time() - 8 * 86400
        self._set_pcm_last_use(pcm, stale)
        self.assertEqual(self.app.max_inflight, 8)
        probing, release, requesting_pcm = threading.Event(), threading.Event(), threading.Event()
        probe = lib_audio.probe_audio_rate
        load_pcm = lib_audio.load_presentation

        def held_probe(path):
            if threading.current_thread().name == "held-sweep":
                probing.set()
                if not release.wait(12):
                    raise TimeoutError("sweep probe gate timed out")
            return probe(path)

        def observed_load(*args, **kwargs):
            requesting_pcm.set()
            return load_pcm(*args, **kwargs)

        with concurrent.futures.ThreadPoolExecutor(8) as pool, \
             patch.object(lib_audio, "probe_audio_rate", side_effect=held_probe), \
             patch.object(lib_audio, "load_presentation", side_effect=observed_load):
            sweep = threading.Thread(target=self.app.sweep_disk_cache, name="held-sweep")
            sweep.start()
            try:
                self.assertTrue(probing.wait(4))
                segments, during_probe = self._segments_while_held(pool, url, 8, requesting_pcm)
            finally:
                release.set()
                sweep.join(5)
            self.assertFalse(sweep.is_alive())
            self.assertEqual([future.result(6)[0] for future in segments], [200] * 8)
        self.assertEqual(during_probe, ([200] * 8, 0, 200))
        self.assertTrue(pcm.is_file(), "playback renewed PCM during validation")

    def test_peaks_reduction_does_not_consume_playback_admission(self) -> None:
        _, url, key, sha = self._resident_pcm_segment_miss()
        self.assertEqual(self.app.max_inflight, 8)
        reduce = lib_audio.reduce_presentation_peaks
        load_pcm = lib_audio.load_presentation
        reducing, release, requesting_pcm = threading.Event(), threading.Event(), threading.Event()
        path = f"/internal/sources/{VIDEO}/peaks"
        body = json.dumps({"sourceId": SOURCE, "sourceKey": key, "sourceSha256": sha}).encode()

        def held_reduction(*args, **kwargs):
            reducing.set()
            if not release.wait(12):
                raise TimeoutError("peaks reduction gate timed out")
            return reduce(*args, **kwargs)

        def observed_load(*args, **kwargs):
            requesting_pcm.set()
            return load_pcm(*args, **kwargs)

        with concurrent.futures.ThreadPoolExecutor(8) as pool, \
             patch.object(lib_audio, "reduce_presentation_peaks", side_effect=held_reduction), \
             patch.object(lib_audio, "load_presentation", side_effect=observed_load):
            peaks = pool.submit(self._req, path, "POST", self._service("POST", path, body), body)
            try:
                self.assertTrue(reducing.wait(4))
                segments, during_reduction = self._segments_while_held(pool, url, 7, requesting_pcm)
            finally:
                release.set()
            self.assertEqual(peaks.result(6)[0], 200)
            self.assertEqual([future.result(6)[0] for future in segments], [200] * 7)
        self.assertEqual(during_reduction, ([200] * 7, 0, 200))

    def test_recent_pcm_read_without_atime_update_renews_retention(self) -> None:
        origin, url, _, _ = self._resident_pcm_segment_miss()
        pcm = lib_audio.presentation_pcm_path(origin.audio_source)
        before = pcm.stat()
        time.sleep(0.15)
        read_started = time.time()
        status, _, payload = self._req(url)
        self.assertEqual(status, 200, payload)
        self.assertEqual(pcm.stat().st_atime_ns, before.st_atime_ns)
        cutoff = (max(before.st_atime, before.st_mtime) + read_started) / 2
        self.assertLess(cutoff, read_started)
        self.assertIsNone(self.app._evict_idle_pcm(pcm, cutoff))
        self.assertTrue(pcm.is_file())

    def test_sweep_rechecks_every_validated_inode_before_unlink(self) -> None:
        self._prepare(self._write_source(15360, 48000))
        original = self.cache / "sources" / SOURCE / "original.mp4"
        pcm = lib_audio.presentation_pcm_path(original)
        meta = lib_audio.presentation_meta_path(original)
        self._set_pcm_last_use(pcm, time.time() - 8 * 86400)
        cutoff = time.time() - 7 * 86400
        validate = lib_audio.can_restore_presentation

        for path in (original, pcm, meta):
            with self.subTest(path=path.name):
                def replace_after_validation(*args):
                    self.assertTrue(validate(*args))
                    replacement = path.with_suffix(".replacement")
                    replacement.write_bytes(path.read_bytes())
                    info = path.stat()
                    os.utime(replacement, ns=(info.st_atime_ns, info.st_mtime_ns))
                    replacement.replace(path)
                    return True

                with patch.object(lib_audio, "can_restore_presentation", side_effect=replace_after_validation):
                    self.assertIsNone(self.app._evict_idle_pcm(pcm, cutoff))
                self.assertTrue(pcm.is_file())
        size = pcm.stat().st_size
        self.assertEqual(self.app._evict_idle_pcm(pcm, cutoff), size)

    def test_mezzanine_stss_sha_and_16k(self) -> None:
        key = self._write_source(15360, 16000)
        prepared = self._prepare(key)
        self.assertTrue(prepared["ready"])
        self.assertFalse(prepared["hasBFrames"])
        self.assertEqual(prepared["timescale"], 15360)
        mezz = self.cache / "sources" / SOURCE / "mezz.mp4"
        original = self.cache / "sources" / SOURCE / "original.mp4"
        self.assertNotEqual(lib_origin.sha256_file(mezz), lib_origin.sha256_file(original))
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=has_b_frames,time_base", "-of", "json", str(mezz)],
            stdout=subprocess.PIPE, check=True,
        )
        stream = json.loads(probe.stdout)["streams"][0]
        self.assertEqual(stream["has_b_frames"], 0)
        self.assertEqual(stream["time_base"], "1/15360")
        self.assertIn(b"stss", mezz.read_bytes())
        audio = json.loads((original.with_suffix(".mp4.ppcm.json")).read_text())
        self.assertEqual(audio["resampled_from"], 16000)
        self.assertGreater(audio["samples"], 16000)

    def test_idle_pcm_is_evicted_and_a_later_playback_miss_regenerates_it(self) -> None:
        key = self._write_source(15360, 48000)
        prepared = self._prepare(key)
        original = self.cache / "sources" / SOURCE / "original.mp4"
        pcm = lib_audio.presentation_pcm_path(original)
        origin, url = self._publish_segment(key, prepared["sha256"])
        status, _, first = self._req(url)
        self.assertEqual(status, 200)
        drain_thumbnails()
        recently_used = time.time() - 6 * 86400
        stale = time.time() - 8 * 86400
        self._set_pcm_last_use(pcm, recently_used)
        getattr(self.app, "sweep_disk_cache", lambda: None)()
        self.assertTrue(pcm.is_file())
        cutoff = int(stale)
        self._set_pcm_last_use(pcm, cutoff)
        self.assertIsNotNone(self.app._evict_idle_pcm(pcm, cutoff))
        self.assertFalse(pcm.exists())
        self._discard_segment(origin)
        status, _, rebuilt = self._req(url)
        self.assertEqual(status, 200, rebuilt)
        self.assertEqual(rebuilt, first)
        self.assertTrue(pcm.is_file())

    def test_idle_legacy_pcm_binding_remains_playable(self) -> None:
        key = self._write_source(15360, 48000)
        origin, url = self._publish_segment(key, self._prepare(key)["sha256"])
        original = self.cache / "sources" / SOURCE / "original.mp4"
        meta = lib_audio.presentation_meta_path(original)
        record = json.loads(meta.read_text())
        legacy = dict(record)
        legacy.pop("input_rate")
        meta.write_text(json.dumps(legacy))
        status, _, first = self._req(url)
        self.assertEqual(status, 200, first)
        drain_thumbnails()

        self._sweep_stale_pcm(original)
        self._discard_segment(origin)
        status, _, rebuilt = self._req(url)
        self.assertEqual(status, 200, rebuilt)
        self.assertEqual(rebuilt, first)
        pcm = lib_audio.presentation_pcm_path(original)
        self.assertTrue(pcm.is_file())

        for field, value in (
            ("pcm", "different.ppcm"), ("source", "different.mp4"), ("samples", 1),
            ("source_sha256", "0" * 64), ("pcm_sha256", "0" * 64), ("audio_stream", "0:a:1"),
        ):
            with self.subTest(field=field):
                meta.write_text(json.dumps({**record, field: value}))
                self._sweep_stale_pcm(original)
                self.assertTrue(pcm.is_file())

        for invalid in ({**record, "input_rate": 44100, "resampled_from": 44100},
                        {field: value for field, value in record.items() if field != "resampled_from"}, []):
            with self.subTest(record=invalid):
                meta.write_text(json.dumps(invalid))
                self._sweep_stale_pcm(original)
                self.assertTrue(pcm.is_file())

        meta.write_text(json.dumps(record))
        original.write_bytes(original.read_bytes() + b"\0")
        self._sweep_stale_pcm(original)
        self.assertTrue(pcm.is_file())

    def test_admitted_playback_keeps_its_pcm_binding_during_source_replacement(self) -> None:
        key = self._write_source_at(f"private/source/{VIDEO}/original", 15360, 48000)
        prepared = self._prepare(key)
        origin, url = self._publish_segment(key, prepared["sha256"])
        status, _, first = self._req(url)
        self.assertEqual(status, 200, first)
        drain_thumbnails()
        self._discard_segment(origin)
        self._sweep_stale_pcm(origin.audio_source)

        replacement = self.root / "replacement.mp4"
        subprocess.run([
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(self.objects / key),
            "-f", "lavfi", "-i", "sine=frequency=880:sample_rate=48000:duration=1.2",
            "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", "aac", str(replacement),
        ], check=True)
        entered, release = threading.Event(), threading.Event()
        build_pcm = lib_audio.build_encoder_pcm

        def gated_pcm(*args, **kwargs):
            entered.set()
            if not release.wait(12):
                raise TimeoutError("replacement gate timed out")
            return build_pcm(*args, **kwargs)

        with concurrent.futures.ThreadPoolExecutor(1) as pool, \
             patch.object(lib_audio, "build_encoder_pcm", side_effect=gated_pcm):
            pending = pool.submit(self._req, url)
            try:
                self.assertTrue(entered.wait(4))
                (self.objects / key).write_bytes(replacement.read_bytes())
                second = self._prepare(key)
                self.assertNotEqual(second["sha256"], prepared["sha256"])
            finally:
                release.set()
            status, _, rebuilt = pending.result(6)
        segment = origin.segment_path(0)
        if status == 200:
            self.assertTrue(segment.is_file())
            self.assertTrue(segment.read_bytes() == first, "replacement segment published under old binding")
            self.assertEqual(rebuilt, first)
        else:
            self.assertEqual(status, 410, rebuilt)
            self.assertFalse(segment.exists())
            self.assertFalse(lib_origin.sidecar_path(segment).exists())

    def test_unrelated_playback_is_not_blocked_by_source_prepare(self) -> None:
        key = self._write_source(15360, 48000)
        origin, url = self._publish_segment(key, self._prepare(key)["sha256"])
        self.httpd.admit = threading.BoundedSemaphore(2)
        video = "otherpcmvid01"
        other_key = f"private/source/{video}/original"
        self.store.put_source(SourceRow(video, other_key, "0" * 64, "LIVE"))
        (self.objects / other_key).parent.mkdir(parents=True)
        (self.objects / other_key).write_bytes((self.objects / key).read_bytes())
        original = origin.audio_source
        selector = getattr(lib_audio, "source_cache_lock", None)
        target = "otherpcm00000"
        if selector is not None:
            lock = selector(original)
            self.assertIs(lock, selector(original.with_name("silent.m4a")))
            candidates = (f"otherpcm{i:05}" for i in range(10000))
            target = next((name for name in candidates
                           if lock is selector(original.parent.parent / name / original.name)), target)
            del lock
        path = f"/internal/sources/{video}/prepare"
        body = json.dumps({"sourceId": target, "sourceKey": other_key}).encode()
        entered, release, requesting_pcm = threading.Event(), threading.Event(), threading.Event()
        build_mezz = server.build_mezzanine
        load_pcm = lib_audio.load_presentation

        def gated_mezz(path, *args, **kwargs):
            if path.parent.name == target:
                entered.set()
                if not release.wait(12):
                    raise TimeoutError("A1 prepare gate timed out")
            return build_mezz(path, *args, **kwargs)

        def observed_load(path, *args, **kwargs):
            if path == original:
                requesting_pcm.set()
            return load_pcm(path, *args, **kwargs)

        with concurrent.futures.ThreadPoolExecutor(2) as pool, \
             patch.object(server, "build_mezzanine", side_effect=gated_mezz), \
             patch.object(lib_audio, "load_presentation", side_effect=observed_load):
            preparing = pool.submit(self._req, path, "POST", self._service("POST", path, body), body)
            try:
                self.assertTrue(entered.wait(4))
                playing = pool.submit(self._req, url)
                self.assertTrue(requesting_pcm.wait(4))
                try:
                    status, _, payload = playing.result(2)
                    self.assertEqual(status, 200, payload)
                    delayed = False
                except concurrent.futures.TimeoutError:
                    delayed = True
                health = self._req("/health")[0]
            finally:
                release.set()
            self.assertEqual(preparing.result(6)[0], 200)
            self.assertEqual(playing.result(6)[0], 200)
        self.assertEqual((delayed, health), (False, 200))

    def test_prepare_rebinds_evicted_pcm_after_same_key_replacement(self) -> None:
        key = self._write_source_at(f"private/source/{VIDEO}/original", 15360, 48000)
        first = self._prepare(key)
        original = self.cache / "sources" / SOURCE / "original.mp4"
        pcm = lib_audio.presentation_pcm_path(original)
        meta = lib_audio.presentation_meta_path(original)
        old_pcm_sha = json.loads(meta.read_text())["pcm_sha256"]
        drain_thumbnails()
        stale = time.time() - 8 * 86400
        self._set_pcm_last_use(pcm, stale)
        getattr(self.app, "sweep_disk_cache", lambda: None)()
        self.assertFalse(pcm.exists())
        self.assertEqual(json.loads(meta.read_text())["source_sha256"], first["sha256"])

        self._write_source_at(key, 15360, 48000, 1.6)
        expected = lib_origin.sha256_file(self.objects / key)
        self.assertNotEqual(expected, first["sha256"])
        second = self._prepare(key)
        self.assertEqual(second["sha256"], expected)
        mapped, record = lib_audio.load_presentation(original)
        self.assertEqual(record["source_sha256"], expected)
        self.assertEqual(record["pcm_sha256"], lib_origin.sha256_file(pcm))
        self.assertNotEqual(record["pcm_sha256"], old_pcm_sha)
        self.assertEqual(len(mapped), record["samples"])
        lib_audio.clear_sha_cache()
        index, _ = lib_audio.load_audio_index(original)
        self.assertEqual(index.source_sha256, expected)

    def test_prepare_requires_exact_pcm_for_same_source_digest_after_eviction(self) -> None:
        key = self._write_source(15360, 48000)
        first = self._prepare(key)
        original = self.cache / "sources" / SOURCE / "original.mp4"
        pcm = lib_audio.presentation_pcm_path(original)
        meta = lib_audio.presentation_meta_path(original)
        exact = pcm.read_bytes()
        retained = meta.read_bytes()
        drain_thumbnails()
        stale = time.time() - 8 * 86400
        self._set_pcm_last_use(pcm, stale)
        getattr(self.app, "sweep_disk_cache", lambda: None)()
        self.assertFalse(pcm.exists())
        run = subprocess.run

        def decode(cmd, **kwargs):
            if cmd[0] == "ffmpeg" and cmd[-2] == "f32le":
                Path(cmd[-1]).write_bytes(bytes([exact[0] ^ 1]) + exact[1:])
                return subprocess.CompletedProcess(cmd, 0)
            return run(cmd, **kwargs)

        path = f"/internal/sources/{VIDEO}/prepare"
        body = json.dumps({"sourceId": SOURCE, "sourceKey": key}).encode()
        with patch.object(lib_audio.subprocess, "run", side_effect=decode), self.assertLogs("lib_audio", "ERROR"):
            status, _, _ = self._req(path, "POST", self._service("POST", path, body), body)
            self.assertEqual(status, 500)
        self.assertFalse(pcm.exists())
        self.assertEqual(meta.read_bytes(), retained)
        self.assertEqual(self._prepare(key)["sha256"], first["sha256"])
        self.assertEqual(pcm.read_bytes(), exact)
        self.assertEqual(meta.read_bytes(), retained)

    def test_durably_backed_idle_original_and_mezzanine_stay_resident(self) -> None:
        key = self._write_source_at(f"private/source/{VIDEO}/original", 15360, 48000)
        prepared = self._prepare(key)
        original = self.cache / "sources" / SOURCE / "original.mp4"
        mezz = original.with_name("mezz.mp4")
        pcm = lib_audio.presentation_pcm_path(original)
        stale = time.time() - 8 * 86400
        for path in (original, mezz, pcm):
            os.utime(path, (stale, stale))
        self._set_pcm_last_use(pcm, stale)
        drain_thumbnails()
        self.store.put_source(SourceRow(VIDEO, key, prepared["sha256"], "PURGED"))
        getattr(self.app, "sweep_disk_cache", lambda: None)()
        self.assertFalse(pcm.exists())
        self.assertTrue(original.is_file())
        self.assertTrue(mezz.is_file())
        self.assertEqual(lib_origin.sha256_file(original), prepared["sha256"])
        self.assertEqual(lib_origin.sha256_file(mezz), prepared["a1Digest"])

    def test_pcm_regeneration_requires_exact_samples_and_policy(self) -> None:
        original = self.cache / "sources" / SOURCE / "original.mp4"
        original.parent.mkdir(parents=True)
        original.write_bytes(b"synthetic source")
        pcm = lib_audio.presentation_pcm_path(original)
        meta = lib_audio.presentation_meta_path(original)
        exact = b"\0" * 16
        decoded = exact
        run = subprocess.run

        def decode(cmd, **kwargs):
            if cmd[0] != "ffmpeg":
                return run(cmd, **kwargs)
            Path(cmd[-1]).write_bytes(decoded)
            return subprocess.CompletedProcess(cmd, 0)

        with patch.object(lib_audio, "probe_audio_rate", return_value=48000) as rate, \
             patch.object(lib_audio.limits, "timeout_for_source", return_value=1), \
             patch.object(lib_audio.subprocess, "run", side_effect=decode):
            lib_audio.prepare_presentation(original)
            retained = meta.read_bytes()
            stale = time.time() - 8 * 86400
            self._set_pcm_last_use(pcm, stale)
            getattr(self.app, "sweep_disk_cache", lambda: None)()
            self.assertFalse(pcm.exists())
            for decoded, rate.return_value in ((b"x" * len(exact), 48000), (exact[:8], 48000), (exact, 16000)):
                with self.assertLogs("lib_audio", "ERROR"), self.assertRaisesRegex(RuntimeError, "regeneration mismatch"):
                    lib_audio.load_presentation(original)
                self.assertEqual(set(original.parent.iterdir()), {original, meta})
                self.assertEqual(meta.read_bytes(), retained)
            rate.return_value = 48000
            mapped, record = lib_audio.load_presentation(original)
            self.assertEqual(mapped.tobytes(), exact)
            self.assertEqual(record, json.loads(retained))
            self.assertEqual(meta.read_bytes(), retained)

    def test_pcm_sweep_and_health_finish_while_download_lock_is_held(self) -> None:
        self._prepare(self._write_source(15360, 48000))
        pcm = lib_audio.presentation_pcm_path(self.cache / "sources" / SOURCE / "original.mp4")
        stale = time.time() - 8 * 86400
        self._set_pcm_last_use(pcm, stale)
        sweep = threading.Thread(target=getattr(self.app, "sweep_disk_cache", lambda: None))
        status = []
        health = threading.Thread(target=lambda: status.append(self._req("/health")[0]))
        with self.app._download_lock:
            sweep.start()
            health.start()
            sweep.join(2)
            health.join(2)
            finished = not sweep.is_alive() and not health.is_alive()
        sweep.join(5)
        health.join(5)
        self.assertTrue(finished, "sweep and /health must finish with download admission busy")
        self.assertEqual(status, [200])
        self.assertFalse(pcm.exists())

    def test_idle_pcm_skips_open_mapped_and_prepare_locked_files(self) -> None:
        self._prepare(self._write_source(15360, 48000))
        original = self.cache / "sources" / SOURCE / "original.mp4"
        pcm = lib_audio.presentation_pcm_path(original)
        stale = time.time() - 8 * 86400
        sweep = getattr(self.app, "sweep_disk_cache", lambda: None)
        drain_thumbnails()
        with pcm.open("rb") as stream:
            self._set_pcm_last_use(pcm, stale)
            sweep()
            self.assertTrue(pcm.is_file())
            mapped = mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ, trackfd=False)
        with mapped:
            self._set_pcm_last_use(pcm, stale)
            sweep()
            self.assertTrue(pcm.is_file())
        with lib_audio.source_cache_lock(original):
            worker = threading.Thread(target=sweep)
            worker.start()
            worker.join(5)
            self.assertFalse(worker.is_alive())
            self.assertTrue(pcm.is_file())
        with self.app._source_preparation(SOURCE):
            sweep()
            self.assertTrue(pcm.is_file())
        sweep()
        self.assertFalse(pcm.exists())

    def test_pcm_sweep_isolates_candidate_errors_and_logs_reclaim(self) -> None:
        self._prepare(self._write_source(15360, 48000))
        original = self.cache / "sources" / SOURCE / "original.mp4"
        second = original.parent.with_name("second")
        second.mkdir()
        pcm = lib_audio.presentation_pcm_path(original)
        for path in (original, pcm, lib_audio.presentation_meta_path(original)):
            (second / path.name).write_bytes(path.read_bytes())
        pcm_size = pcm.stat().st_size
        stale = time.time() - 8 * 86400
        for candidate in (pcm, second / pcm.name):
            self._set_pcm_last_use(candidate, stale)
        evict = getattr(self.app, "_evict_idle_pcm", lambda *_: None)
        failed = []

        def evict_after_failure(path, cutoff):
            if not failed:
                failed.append(path)
                raise OSError("candidate unavailable")
            return evict(path, cutoff)

        with patch.object(self.app, "_evict_idle_pcm", side_effect=evict_after_failure, create=True), \
             patch("sys.stdout") as output:
            getattr(self.app, "sweep_disk_cache", lambda: None)()
        self.assertEqual(list((self.cache / "sources").glob("*/*.ppcm")), failed)
        logged = "".join(call.args[0] for call in output.write.call_args_list)
        self.assertRegex(logged, rf"files_evicted=1 bytes_freed={pcm_size} cache_total_bytes=\d+")

    def test_16000_timescale_mezz(self) -> None:
        key = self._write_source(16000, 48000, 0.8)
        prepared = self._prepare(key)
        self.assertEqual(prepared["timescale"], 16000)
        mezz = self.cache / "sources" / SOURCE / "mezz.mp4"
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=time_base,has_b_frames", "-of", "json", str(mezz)],
            stdout=subprocess.PIPE, check=True,
        )
        stream = json.loads(probe.stdout)["streams"][0]
        self.assertEqual(stream["time_base"], "1/16000")
        self.assertEqual(stream["has_b_frames"], 0)

    def test_16000_timescale_segment_muxes(self) -> None:
        key = self._write_source(16000, 48000, 1.0)
        self._prepare(key)
        ranges = [{"start": 0.0, "end": 0.8}]
        self.store.put_revision(RevisionRow(REV, VIDEO, "pendinghash", SOURCE, 1, "READY"))
        body = json.dumps({
            "videoId": VIDEO,
            "sourceId": SOURCE,
            "keepRanges": ranges,
            "captions": [],
            "chapters": [],
        }).encode()
        path = f"/internal/revisions/{REV}/prepare"
        status, _, payload = self._req(path, "POST", self._service("POST", path, body), body)
        self.assertEqual(status, 200, payload)

    def test_seg0_range_cache_and_warm(self) -> None:
        key = self._write_source(15360, 48000, 1.5)
        self._prepare(key)
        ranges = [{"start": 0.0, "end": 0.15}, {"start": 0.45, "end": 0.9}]
        self.store.put_revision(RevisionRow(REV, VIDEO, "pendinghash", SOURCE, 1, "READY"))
        body = json.dumps({
            "videoId": VIDEO,
            "sourceId": SOURCE,
            "keepRanges": ranges,
            "captions": [{"start": 0.02, "end": 0.08, "text": "kept"}, {"start": 0.2, "end": 0.3, "text": "cut"}],
            "chapters": [{"start": 0.0, "end": 0.1, "title": "Open"}],
        }).encode()
        path = f"/internal/revisions/{REV}/prepare"
        status, headers, payload = self._req(
            path,
            "POST",
            self._service("POST", path, body),
            body,
        )
        self.assertEqual(status, 200, payload)
        mac = next((value for key, value in headers.items() if key.lower() == "x-cap-origin-attestation"), "")
        self.assertTrue(service_auth.verify_attestation(SERVICE, mac, payload))
        prepared = json.loads(payload)
        for field in (
            "captionsSha256",
            "chaptersSha256",
            "decodedFrames",
            "initSha256",
            "intentId",
            "playlistHasEndList",
            "playlistSha256",
            "seg0Sha256",
            "segmentCount",
            "thumbnailSha256",
        ):
            self.assertIn(field, prepared)
        self.assertTrue(prepared["playlistHasEndList"])
        self.assertGreaterEqual(prepared["decodedFrames"], 1)
        self.assertGreaterEqual(prepared["seg0DecodedFrames"], 2)
        self.assertLessEqual(prepared["durationSeconds"], 0.7)
        self.store.put_video(VideoRow(VIDEO, True, False, "cap"))
        self.store.put_source(SourceRow(VIDEO, key, lib_origin.sha256_file(self.cache / "sources" / SOURCE / "original.mp4"), "live"))
        self.store.put_revision(RevisionRow(REV, VIDEO, prepared["intentId"], SOURCE, 1, "CURRENT"))
        self.store.put_publication(PublicationRow(VIDEO, REV, 1, 2, 3, current_generation=1))
        token = grant_mod.mint(GRANT, claims())
        status, headers, playlist = self._req(f"/media/{VIDEO}/r/{REV}/playlist.m3u8?t={token}")
        self.assertEqual(status, 200, playlist)
        self.assertIn("no-store", headers.get("Cache-Control", ""))
        self.assertIn(f"init.mp4?t=", playlist.decode())
        self.assertIn("#EXT-X-ENDLIST", playlist.decode())
        self.assertNotIn(b"source", playlist)
        status, headers, init = self._req(f"/media/{VIDEO}/r/{REV}/init.mp4?t={token}", "HEAD")
        self.assertEqual(status, 200)
        self.assertGreater(int(headers.get("Content-Length", "0")), 0)
        self.assertEqual(init, b"")
        status, headers, seg = self._req(f"/media/{VIDEO}/r/{REV}/seg/0.m4s?t={token}", headers={"Range": "bytes=0-15"})
        self.assertEqual(status, 206)
        self.assertTrue(headers.get("Content-Range", "").startswith("bytes 0-15/"))
        self.assertEqual(len(seg), 16)
        self.assertIn("no-store", headers.get("Cache-Control", ""))
        origin = next(iter(self.app._origins.values()))[0]
        self.assertTrue(origin.productions)
        self.assertFalse(all(row["hit"] for row in origin.productions))
        self.assertLessEqual(origin.segments[0].duration_ticks / origin.profile.timescale, 0.2)
        side = origin.segment_path(0).with_name("0.m4s.bind.json")
        attested = origin.ensure(0)
        side.write_text(json.dumps({"encoder": lib_origin.legacy_encoder_hash(origin.profile)}))
        status, _, served = self._req(f"/media/{VIDEO}/r/{REV}/seg/0.m4s?t={token}")
        self.assertEqual(status, 200, served)
        self.assertEqual(served, attested)
        self.assertEqual(hashlib.sha256(served).hexdigest(), prepared["seg0Sha256"])
        origin._segment_bytes.clear()
        status, _, retried = self._req(f"/media/{VIDEO}/r/{REV}/seg/0.m4s?t={token}")
        self.assertIn(status, {200, 500})
        if status == 200:
            self.assertTrue(any(row["integrity_retry"] for row in origin.productions))
            self.assertNotEqual(retried, b"")
        lib_origin.expire_warm(time.time() + 10_000)
        self.assertEqual(lib_origin.warm_status(SOURCE), "miss")
        self.assertTrue(any(row["event"] == "evict" for row in lib_origin.WARM_LOG))
        captions = self._req(f"/media/{VIDEO}/r/{REV}/captions.vtt?t={token}")[2]
        self.assertIn(b"kept", captions)
        self.assertNotIn(b"cut", captions)
        self.app.before_send = lambda _snap: self.store.put_publication(PublicationRow(VIDEO, REV, 1, 99, 3))
        status, _, _ = self._req(f"/media/{VIDEO}/r/{REV}/playlist.m3u8?t={token}")
        self.assertEqual(status, 410)
        self.app.before_send = None
        self.store.put_publication(PublicationRow(VIDEO, REV, 1, 2, 3, current_generation=1))
        seg_path = origin.segment_path(0)
        seg_path.unlink(missing_ok=True)
        seg_path.with_name("0.m4s.bind.json").unlink(missing_ok=True)
        (self.cache / "sources" / SOURCE / "mezz.mp4").unlink()
        status, _, body = self._req(f"/media/{VIDEO}/r/{REV}/seg/0.m4s?t={token}")
        self.assertEqual(status, 500, body)
        self.assertNotIn(b"ftyp", body)
        self.assertNotIn(b"moof", body)

    def test_missing_mezz_refuses_finish(self) -> None:
        self.store.put_revision(RevisionRow(REV, VIDEO, "pendinghash", SOURCE, 1, "READY"))
        body = json.dumps({"videoId": VIDEO, "sourceId": SOURCE, "keepRanges": [{"start": 0, "end": 1}]}).encode()
        path = f"/internal/revisions/{REV}/prepare"
        status, _, payload = self._req(
            path,
            "POST",
            self._service("POST", path, body),
            body,
        )
        self.assertEqual(status, 409, payload)
        self.assertIn(b"mezzanine_required", payload)

    def test_warm_expiry_and_contention(self) -> None:
        key = self._write_source(15360, 48000, 1.2)
        self._prepare(key)
        lib_origin.expire_warm(time.time() + 10_000)
        self.assertEqual(lib_origin.warm_status(SOURCE), "miss")
        mezz = self.cache / "sources" / SOURCE / "mezz.mp4"
        original = self.cache / "sources" / SOURCE / "original.mp4"
        lib_origin.warm_for_source(SOURCE, mezz, original, ttl_s=0.05)
        self.assertEqual(lib_origin.warm_status(SOURCE), "warm")
        time.sleep(0.06)
        self.assertEqual(lib_origin.expire_warm(), 1)
        self.assertEqual(lib_origin.warm_status(SOURCE), "miss")
        stop = threading.Event()

        def burn() -> None:
            while not stop.is_set():
                x = 0
                for i in range(10000):
                    x += i

        thread = threading.Thread(target=burn)
        thread.start()
        try:
            ranges = [{"start": 0.0, "end": 0.15}, {"start": 0.4, "end": 0.8}]
            origin = lib_origin.Origin(
                mezz,
                original,
                self.cache / "contention",
                ranges,
                lib_origin.sha256_file(original),
            )
            lib_audio.reset_aac_pool()
            body = origin.ensure(0)
            init = origin.ensure_init()
            self.assertTrue(body.startswith(b"\x00\x00\x00"))
            row = origin.productions[-1]
            self.assertFalse(row["hit"])
            self.assertTrue(row["aac_pool_miss"])
            reads = {"n": 0}
            real_read = origin._read_bound

            def counting(path, artifact, seg):
                reads["n"] += 1
                return real_read(path, artifact, seg)

            origin._read_bound = counting
            self.assertEqual(origin.ensure(0), body)
            self.assertEqual(origin.ensure_init(), init)
            self.assertEqual(reads["n"], 0)
            import index as index_mod
            probes = index_mod.probe_calls
            again = lib_origin.Origin(
                mezz,
                original,
                self.cache / "ctor-cache",
                [{"start": 0.1, "end": 0.5}],
                lib_origin.sha256_file(original),
            )
            self.assertEqual(index_mod.probe_calls, probes)
            self.assertEqual(again.profile.timescale, origin.profile.timescale)
            print(f"SEG0 ensure_ms={row['ensure_ms']} duration_s={row['duration_s']} aac_miss={row['aac_pool_miss']}")
        finally:
            stop.set()
            thread.join()

    def test_relocated_private_key_prepare_rebuilds_when_bind_sha_mismatches(self) -> None:
        key = f"private/source/{VIDEO}/opaquekey01"
        self._write_source_at(key, 15360, 48000, 1.2)
        self.store.put_source(SourceRow(VIDEO, key, "a" * 64, "PURGED"))
        first = self._prepare(key)
        self.assertEqual(first["sourceKey"], key)
        self._write_source_at("tmp/replacement.mp4", 15360, 48000, 1.6)
        (self.objects / key).write_bytes((self.objects / "tmp/replacement.mp4").read_bytes())
        body = json.dumps({"sourceId": SOURCE, "sourceKey": key, "videoId": VIDEO}).encode()
        path = f"/internal/sources/{VIDEO}/prepare"
        status, _, payload = self._req(path, "POST", self._service("POST", path, body), body)
        self.assertEqual(status, 200, payload)
        second = json.loads(payload)
        self.assertEqual(second["sourceKey"], key)
        self.assertNotEqual(second["sha256"], first["sha256"])
        denied = json.dumps({
            "sourceId": SOURCE,
            "sourceKey": f"owner/{VIDEO}/source/original.mp4",
            "videoId": VIDEO,
        }).encode()
        status, _, payload = self._req(path, "POST", self._service("POST", path, denied), denied)
        self.assertEqual(status, 409, payload)


if __name__ == "__main__":
    unittest.main(verbosity=2)
