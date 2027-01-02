import base64
import json
import os
import struct
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from fractions import Fraction
from pathlib import Path
from threading import Event
from unittest import mock

import numpy as np

import lib_audio
import lib_origin
import mezzanine
import server
from publication import MemoryPublication, PublicationRow, RevisionRow, SourceRow
from storage import LocalObjectStore


def _edit_audio_track(data: bytes, parent: bytes = b"") -> bytes:
    parts = []
    offset = 0
    while offset < len(data):
        length, kind = struct.unpack_from(">I4s", data, offset)
        body = data[offset + 8:offset + length]
        if kind in (b"moov", b"edts") or (kind == b"trak" and b"soun" in body):
            body = _edit_audio_track(body, kind)
        elif kind == b"tkhd" and parent == b"trak":
            body = body[:20] + struct.pack(">I", 94 * 1024) + body[24:]
        elif kind == b"elst":
            body = struct.pack(">IIiiiiii", 0, 2, 47 * 1024, 1024, 65536, 47 * 1024, 95 * 1024, 65536)
        parts.append(struct.pack(">I4s", 8 + len(body), kind) + body)
        offset += length
    return b"".join(parts)


class AudioPresentationClock(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.source = self.root / "original.mp4"
        self.mezz = self.root / "mezz.mp4"

    def fixture(self, duration: int, audio_filter: str = "anull", rate: int = 48000) -> None:
        subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"testsrc2=size=64x48:rate=30:duration={duration}",
             "-f", "lavfi", "-i", f"aevalsrc=0.25*sin(2*PI*(330*t+90*t*t)):s={rate}:d={duration}",
             "-af", audio_filter, "-c:v", "libx264", "-bf", "0", "-c:a", "aac",
             "-movie_timescale", str(rate), str(self.source)],
            check=True, timeout=30,
        )

    def prepare_origin(self, duration: int) -> lib_origin.Origin:
        mezzanine.build_mezzanine(self.source, self.mezz)
        lib_audio.build_audio_index(self.source)
        lib_audio.prepare_presentation(self.source)
        return lib_origin.Origin(
            self.mezz, self.source, self.root / "cache", [{"start": 0, "end": duration}],
            lib_origin.sha256_file(self.source),
        )

    def assert_no_timestamped_pcm(self) -> None:
        pcm = lib_audio.presentation_pcm_path(self.source, lib_audio.TIMESTAMPED_PCM)
        meta = lib_audio.presentation_meta_path(self.source, lib_audio.TIMESTAMPED_PCM)
        self.assertFalse(pcm.exists())
        self.assertFalse(meta.exists())
        self.assertEqual(list(self.root.glob(f".{pcm.name}.*.tmp")), [])

    def test_repeated_single_aac_frame_holes_select_timestamped_pcm(self) -> None:
        self.fixture(3, r"aselect=not(eq(mod(n\,9)\,4))")
        with closing(lib_audio._decoded_audio_frames(self.source, 30)) as matches:
            frames = [tuple(map(int, frame.groups())) for frame in matches]
        holes = [current[0] - previous[0] - previous[2] for previous, current in zip(frames, frames[1:])]
        self.assertGreater(holes.count(1024), 10)
        self.assertEqual(set(holes), {0, 1024})
        origin = self.prepare_origin(3)
        legacy = lib_origin.Origin(
            self.mezz, self.source, origin.cache_root, origin.ranges, origin.source_sha256,
            expected_rev=lib_origin.revision_content_hash(
                origin.ranges, origin.source_sha256, lib_origin.encoder_config_hash(origin.profile),
            ),
        )
        self.assertIsNone(legacy.pcm_decode)
        self.assertEqual(origin.pcm_decode, lib_audio.TIMESTAMPED_PCM)
        strict, _ = lib_audio.load_presentation(self.source, origin.pcm_decode)
        flat, _ = lib_audio.load_presentation(self.source, legacy.pcm_decode)
        self.assertGreater(len(strict) - len(flat), 10 * 1024)
        start = next(frame[0] + frame[2] for frame, gap in zip(frames, holes) if gap)
        self.assertEqual(float(np.max(np.abs(strict[start + 32:start + 992]))), 0)
        self.assertGreater(float(np.max(np.abs(flat[start + 32:start + 992]))), 0.1)

    def test_late_continuous_aac_preserves_leading_silence(self) -> None:
        self.fixture(3, "asetpts=PTS+0.75/TB")
        clock = lib_audio.probe_audio_clock(self.source, Fraction(3))
        self.assertEqual((clock.gaps, clock.overlaps), (0, 0))
        self.assertGreater(clock.max_gap_samples, 34_000)
        origin = self.prepare_origin(3)
        legacy, _ = lib_audio.load_presentation(self.source)
        self.assertGreater(float(np.max(np.abs(legacy[:4800]))), 0.1)
        self.assertEqual(origin.pcm_decode, lib_audio.TIMESTAMPED_PCM)
        strict, _ = lib_audio.load_presentation(self.source, origin.pcm_decode)
        self.assertEqual(float(np.max(np.abs(strict[:34_000]))), 0)
        self.assertGreater(float(np.max(np.abs(strict[36_000:40_800]))), 0.1)

    def test_automatic_selection_rejects_an_oversized_leading_hole(self) -> None:
        self.fixture(5, "atrim=end=0.8,asetpts=PTS+9/TB")
        with self.assertRaisesRegex(lib_audio.AudioTimestampGapTooLarge, "timestamp gap.*8 seconds"):
            self.prepare_origin(5)
        self.assert_no_timestamped_pcm()

    def test_revision_peaks_preserve_the_bound_pcm_timeline(self) -> None:
        self.fixture(4, r"aselect=not(between(t\,1\,2.2))")
        origin = self.prepare_origin(4)
        legacy_hash = lib_origin.revision_content_hash(
            origin.ranges, origin.source_sha256, lib_origin.encoder_config_hash(origin.profile),
        )
        store = MemoryPublication()
        app = server.OriginApp(store, LocalObjectStore(self.root / "objects"), origin.cache_root, b"g" * 32, b"s" * 32)
        video = "audio-video"
        key = f"private/source/{video}/original"
        store.put_source(SourceRow(video, key, origin.source_sha256, "LIVE"))
        body = {"sourceId": "audio-source", "sourceKey": key, "sourceSha256": origin.source_sha256, "sourceDuration": 4}

        def peaks(revision_id=None):
            payload = body if revision_id is None else {**body, "revisionId": revision_id}
            status, raw, *_ = app._prepare_peaks(video, {"_body": json.dumps(payload)})
            self.assertEqual(status, 200, raw)
            response = json.loads(raw)
            self.assertEqual(response.get("revisionId"), revision_id)
            return base64.b64decode(response["peaks"])

        with (
            mock.patch.object(app, "_source_files", return_value=(self.mezz, self.source, origin.source_sha256)),
            mock.patch.object(app, "_materialize_original", return_value=self.source),
        ):
            legacy_peaks = peaks()
            for generation, (revision_id, content_hash) in enumerate(
                (("legacy-audio", legacy_hash), ("strict-audio", origin.rev)), 1,
            ):
                store.put_revision(RevisionRow(revision_id, video, "intent", "audio-source", generation, "CURRENT"))
                store.put_publication(PublicationRow(video, revision_id, generation, generation, 1, generation))
                app._persist_ranges(revision_id, origin.ranges)
                server._write_namespace(app.cache, revision_id, content_hash)
                bound = peaks(revision_id)
                if content_hash == legacy_hash:
                    self.assertEqual(bound, legacy_peaks)
                else:
                    middle = 64 + 150 * 2
                    self.assertNotEqual(legacy_peaks[middle:middle + 2], b"\0\0")
                    self.assertEqual(bound[middle:middle + 2], b"\0\0")
                    self.assertNotEqual(bound[64 + 235 * 2:64 + 236 * 2], b"\0\0")
            missing = {**body, "revisionId": "missing-audio"}
            self.assertEqual(app._prepare_peaks(video, {"_body": json.dumps(missing)})[0], 404)

    def test_strict_pcm_reuse_does_not_decode_a_source_bound_clock_again(self) -> None:
        self.fixture(7, r"aselect=not(between(t\,1\,2.2))")
        decode = lib_audio.TIMESTAMPED_PCM
        prepared = lib_audio.prepare_presentation(self.source, decode=decode, video_duration=Fraction(7))
        lib_audio._probe_audio_clock.cache_clear()
        with mock.patch.object(lib_audio, "_decoded_audio_frames", side_effect=AssertionError("clock scan")):
            reused = lib_audio.prepare_presentation(self.source, decode=decode, video_duration=Fraction(6))
            self.assertTrue(reused["reused"])
            self.assertEqual(reused["pcm_sha256"], prepared["pcm_sha256"])
            with self.assertRaisesRegex(lib_audio.AudioRejected, "exceeds.*video.*tail"):
                lib_audio.prepare_presentation(self.source, decode=decode, video_duration=Fraction(1, 2))

    def test_strict_pcm_clock_receipt_is_backfilled_and_bound_to_source_bytes(self) -> None:
        self.fixture(4, r"aselect=not(between(t\,1\,2.2))")
        original = self.source.read_bytes()
        self.source.write_bytes(original + b"\0\0\0\x09freeA")
        decode = lib_audio.TIMESTAMPED_PCM
        prepared = lib_audio.prepare_presentation(self.source, decode=decode, video_duration=Fraction(4))
        meta = lib_audio.presentation_meta_path(self.source, decode)
        record = json.loads(meta.read_text())
        del record["decoded_clock"]
        meta.write_text(json.dumps(record))
        lib_audio._probe_audio_clock.cache_clear()
        with mock.patch.object(lib_audio, "_decoded_audio_frames", wraps=lib_audio._decoded_audio_frames) as scans:
            reused = lib_audio.prepare_presentation(self.source, decode=decode, video_duration=Fraction(4))
            scans.assert_called_once()
        self.assertTrue(reused["reused"])
        self.assertEqual(json.loads(meta.read_text()), prepared)

        before = self.source.stat()
        self.source.write_bytes(original + b"\0\0\0\x09freeB")
        os.utime(self.source, ns=(before.st_atime_ns, before.st_mtime_ns))
        with mock.patch.object(lib_audio, "_decoded_audio_frames", wraps=lib_audio._decoded_audio_frames) as scans:
            rebuilt = lib_audio.prepare_presentation(self.source, decode=decode, video_duration=Fraction(4))
            scans.assert_called_once()
        self.assertNotEqual(rebuilt["source_sha256"], prepared["source_sha256"])
        self.assertEqual(rebuilt["pcm_sha256"], prepared["pcm_sha256"])

    def test_edit_list_preroll_keeps_legacy_hashes_and_pcm(self) -> None:
        self.fixture(4)
        self.source.write_bytes(_edit_audio_track(self.source.read_bytes()))
        origin = self.prepare_origin(4)
        self.assertTrue(np.any(np.diff(origin.audio_index.pts) < 0))
        main_pcm = subprocess.check_output(
            ["ffmpeg", "-v", "error", "-i", str(self.source), "-map", "0:a:0", "-vn",
             "-ac", "2", "-ar", "48000", "-f", "f32le", "-"],
            timeout=30,
        )
        self.assertEqual(len(main_pcm), 94 * 1024 * 8)
        encoder = lib_origin.encoder_config_hash(origin.profile)
        self.assertEqual(origin.encoder_hash, encoder)
        self.assertEqual(origin.rev, lib_origin.revision_content_hash(origin.ranges, origin.source_sha256, encoder))
        self.assertIsNone(origin.pcm_decode)
        self.assertEqual(lib_audio.presentation_pcm_path(self.source).read_bytes(), main_pcm)
        self.assert_no_timestamped_pcm()

    def test_v1_revision_and_pcm_are_isolated_from_strict_policy(self) -> None:
        self.fixture(4, "aselect=not(between(t\\,1\\,2.2))")
        previous_policy = "packet-timestamps-v1"
        with mock.patch.object(lib_audio, "TIMESTAMPED_PCM", previous_policy):
            previous = self.prepare_origin(4)
        previous.ensure_init()
        previous.ensure(0)
        previous_meta = lib_audio.presentation_meta_path(self.source, previous_policy)
        previous_record = json.loads(previous_meta.read_text())
        del previous_record["strict_decode"]
        previous_meta.write_text(json.dumps(previous_record))

        revision = RevisionRow("old-audio", "audio-video", "intent", "audio-source", 1, "CURRENT")
        store = MemoryPublication()
        store.put_revision(revision)
        app = server.OriginApp(store, LocalObjectStore(self.root / "objects"), previous.cache_root, b"g" * 32, b"s" * 32)
        app._persist_ranges(revision.revision_id, previous.ranges)
        server._write_namespace(app.cache, revision.revision_id, previous.rev)
        with mock.patch.object(app, "_source_files", return_value=(self.mezz, self.source, previous.source_sha256)):
            with self.subTest("previous revision"):
                with mock.patch.object(lib_audio, "prepare_presentation", wraps=lib_audio.prepare_presentation) as prepare:
                    for artifact in ("playlist.m3u8", "init.mp4", "seg/0.m4s"):
                        match = server.ARTIFACT_RE.match(f"/internal/revisions/{revision.revision_id}/artifact/{artifact}")
                        self.assertIsNotNone(match)
                        self.assertEqual(app._internal_artifact(match)[:2], (500, b"unavailable"))
                    with self.assertRaisesRegex(lib_origin.CacheIntegrityError, "revision binding.*supported"):
                        app._origin_for(revision.video_id, revision.source_id, previous.ranges, revision_id=revision.revision_id)
                    prepare.assert_not_called()
            with self.subTest("fresh revision"):
                fresh = app._origin_for(revision.video_id, revision.source_id, previous.ranges)
                self.assertEqual(fresh.pcm_decode, "packet-timestamps-v2")
                self.assertNotEqual(fresh.rev, previous.rev)
                fresh_meta = lib_audio.presentation_meta_path(self.source, fresh.pcm_decode)
                self.assertEqual(json.loads(fresh_meta.read_text())["decode"], fresh.pcm_decode)
                self.assertEqual(json.loads(previous_meta.read_text()), previous_record)
                self.assertEqual(server._namespace(app.cache, revision.revision_id), previous.rev)

    def test_non_aac_detection_does_not_decode_frames(self) -> None:
        source = self.root / "audio.ogg"
        subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "anullsrc=r=48000:d=1", "-c:a", "libopus", str(source)],
            check=True, timeout=30,
        )
        with mock.patch.object(subprocess, "Popen", wraps=subprocess.Popen) as processes:
            self.assertFalse(lib_audio.has_timestamp_discontinuity(source, Fraction(1)))
        self.assertEqual([call.args[0][0] for call in processes.call_args_list], ["ffprobe"])

    def test_frame_scan_kills_and_reaps_timed_out_child(self) -> None:
        self.fixture(1)
        popen = subprocess.Popen
        scans = []

        def partial_frame(command, *args, **kwargs):
            if "asettb=1/sr,ashowinfo" not in command:
                return popen(command, *args, **kwargs)
            script = "import os, time; os.write(2, b'partial frame'); time.sleep(20)"
            process = popen([sys.executable, "-c", script], *args, **kwargs)
            scans.append(process)
            return process

        with mock.patch.object(subprocess, "Popen", side_effect=partial_frame), mock.patch.object(
            server.limits, "timeout_for_duration", return_value=0.25,
        ):
            with self.assertRaisesRegex(server.limits.InputRejected, "subprocess timeout"):
                lib_audio.probe_audio_clock(self.source, Fraction(1))
        self.assertEqual(len(scans), 1)
        self.assertIsNotNone(scans[0].returncode)
        self.assertTrue(scans[0].stderr.closed)

    def test_damaged_packet_cannot_commit_timestamped_pcm(self) -> None:
        self.fixture(4, "aselect=not(between(t\\,1\\,2.2)),asetpts=PTS+0.25/TB", rate=44100)
        packets = json.loads(subprocess.check_output(
            ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_packets",
             "-show_entries", "packet=pts_time,pos,size", "-of", "json", str(self.source)],
            timeout=30,
        ))["packets"]
        victim = next(packet for packet in packets if float(packet["pts_time"]) > 3.1)
        with self.source.open("r+b") as output:
            output.seek(int(victim["pos"]))
            output.write(b"\xff" * int(victim["size"]))
        with self.assertRaisesRegex(RuntimeError, r"AAC|decod"):
            self.prepare_origin(4)
        self.assert_no_timestamped_pcm()

    def test_late_audio_cannot_expand_pcm_past_the_video_and_tail(self) -> None:
        self.fixture(2, "asetpts=PTS+if(gte(T\\,1)\\,60/TB\\,0)")
        with mock.patch.object(server.limits, "MAX_DURATION_S", 5):
            self.assertIsNone(server._reject_bad_media(self.source))
            with self.assertRaisesRegex(RuntimeError, "exceeds.*video.*tail"):
                self.prepare_origin(2)
        self.assert_no_timestamped_pcm()

    def test_large_timestamp_jump_is_rejected_before_resampling(self) -> None:
        subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=gray:s=64x48:r=1:d=901",
             "-f", "lavfi", "-i", "sine=r=96000:d=1", "-af", r"asetpts=PTS+if(gte(T\,0.5)\,900/TB\,0)",
             "-c:v", "libx264", "-g", "1", "-bf", "0", "-c:a", "aac", "-ac", "2", str(self.source)],
            check=True, timeout=30,
        )
        duration = Fraction(901)
        self.assertIsNone(server._reject_bad_media(self.source))
        self.assertTrue(lib_audio.has_timestamp_discontinuity(self.source, duration))
        with mock.patch.object(lib_audio, "presentation_decode_command", wraps=lib_audio.presentation_decode_command) as command:
            with self.assertRaisesRegex(lib_audio.AudioRejected, "timestamp gap.*8 seconds"):
                lib_audio.prepare_presentation(self.source, decode=lib_audio.TIMESTAMPED_PCM, video_duration=duration)
        command.assert_not_called()
        self.assert_no_timestamped_pcm()

    def test_large_leading_gap_is_rejected_in_explicit_timestamped_decode(self) -> None:
        self.fixture(1, "asetpts=PTS+9/TB", rate=96000)
        with self.assertRaisesRegex(lib_audio.AudioRejected, "timestamp gap.*8 seconds"):
            lib_audio.prepare_presentation(self.source, decode=lib_audio.TIMESTAMPED_PCM, video_duration=Fraction(10))
        self.assert_no_timestamped_pcm()

    def test_waiting_strict_decode_times_out_while_legacy_runs_and_slot_recovers(self) -> None:
        self.fixture(4, r"aselect=not(between(t\,1\,2.2))")
        first_duration = Fraction(4)
        waiting_duration = Fraction(5)
        clock = lib_audio.probe_audio_clock(self.source, first_duration)
        run = subprocess.run
        timeout_for_duration = server.limits.timeout_for_duration
        entered = Event()
        release = Event()

        def decode(command, *args, **kwargs):
            if "-xerror" in command and not entered.is_set():
                entered.set()
                if not release.wait(5):
                    raise AssertionError("strict decode did not get released")
                return subprocess.CompletedProcess(command, 1, b"", b"fixture decode failure")
            return run(command, *args, **kwargs)

        with (
            mock.patch.object(lib_audio, "probe_audio_clock", return_value=clock),
            mock.patch.object(server.limits, "timeout_for_duration", side_effect=lambda duration: (
                0.1 if duration == waiting_duration else timeout_for_duration(duration)
            )),
            mock.patch.object(subprocess, "run", side_effect=decode),
            ThreadPoolExecutor(1) as pool,
        ):
            decode_policy = lib_audio.TIMESTAMPED_PCM
            first = pool.submit(lib_audio.prepare_presentation, self.source, decode=decode_policy, video_duration=first_duration)
            try:
                self.assertTrue(entered.wait(5))
                self.assertGreater(lib_audio.prepare_presentation(self.source)["samples"], 0)
                self.assertFalse(first.done())
                with self.assertRaisesRegex(server.limits.InputRejected, "timestamped PCM decode slot"):
                    lib_audio.prepare_presentation(self.source, decode=decode_policy, video_duration=waiting_duration)
            finally:
                release.set()
            with self.assertRaisesRegex(RuntimeError, "fixture decode failure"):
                first.result(timeout=5)
            self.assert_no_timestamped_pcm()
            recovered = lib_audio.prepare_presentation(self.source, decode=decode_policy, video_duration=first_duration)
            self.assertGreater(recovered["samples"], 0)

    def test_audio_within_tail_uses_the_video_decode_timeout(self) -> None:
        self.fixture(2, "asetpts=PTS+if(gte(T\\,1)\\,4/TB\\,0)")
        with mock.patch.object(server.limits, "MAX_DURATION_S", 5), mock.patch.object(
            subprocess, "run", wraps=subprocess.run,
        ) as runs, mock.patch.object(lib_audio, "_probe_audio_clock", wraps=lib_audio._probe_audio_clock) as scans:
            origin = self.prepare_origin(2)
        self.assertEqual(origin.pcm_decode, lib_audio.TIMESTAMPED_PCM)
        scan_timeout = server.limits.timeout_for_duration(2)
        self.assertTrue(scans.called)
        self.assertEqual({call.args[2] for call in scans.call_args_list}, {scan_timeout})
        decode_timeouts = [call.kwargs["timeout"] for call in runs.call_args_list if "-xerror" in call.args[0]]
        self.assertEqual(len(decode_timeouts), 1)
        self.assertGreater(decode_timeouts[0], 0)
        self.assertLessEqual(decode_timeouts[0], scan_timeout)
        pcm = lib_audio.presentation_pcm_path(self.source, lib_audio.TIMESTAMPED_PCM)
        self.assertGreater(pcm.stat().st_size, 5 * lib_audio.SR * 8)
        self.assertLessEqual(pcm.stat().st_size, (2 * lib_audio.SR + lib_audio.TAIL_SILENCE_MAX) * 8)
