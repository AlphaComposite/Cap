import json
import struct
import subprocess
import sys
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path
from unittest import mock

import numpy as np

import lib_audio
import lib_origin
import mezzanine
import server
from publication import MemoryPublication, RevisionRow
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
        self.assertEqual(decode_timeouts, [scan_timeout])
        pcm = lib_audio.presentation_pcm_path(self.source, lib_audio.TIMESTAMPED_PCM)
        self.assertGreater(pcm.stat().st_size, 5 * lib_audio.SR * 8)
        self.assertLessEqual(pcm.stat().st_size, (2 * lib_audio.SR + lib_audio.TAIL_SILENCE_MAX) * 8)
