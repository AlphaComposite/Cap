from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import lib_audio
import lib_origin
import mezzanine
import server
import service_auth
from publication import MemoryPublication, RevisionRow
from storage import LocalObjectStore


class TailDiagnosisTests(unittest.TestCase):
    def test_tail_keeps_immutable_plan_and_produces_without_audio(self):
        tb = 30000
        ticks = list(range(0, 5000, 1000)) + list(range(90000, 150000, 1000)) + [37231071]
        durs = [1000] * (len(ticks) - 1) + [250]
        ranges = [
            {"start": 0, "end": 0.15},
            {"start": 3, "end": 5},
            {"start": 1241.03, "end": 1241.18},
        ]
        segments = lib_origin.plan_segments(ranges, ticks, durs, tb)
        timeline = lib_audio.plan_timeline(ranges, ticks, durs, tb)
        grid = lib_audio.assign_grid(segments, timeline)
        self.assertEqual([frame.index for segment in segments for frame in segment.frames], list(range(len(ticks))))
        self.assertEqual(lib_origin.duration_ticks(segments), sum(durs))
        self.assertEqual(len(segments), 3)
        self.assertEqual(grid[-1], (102, 102))
        for segment in segments:
            lib_origin.require_kept(segment.frames, ranges, tb)
        with tempfile.TemporaryDirectory() as tmp:
            origin = object.__new__(lib_origin.Origin)
            origin.segments, origin.ranges, origin.timeline = segments, ranges, timeline
            origin.profile = lib_origin.Profile(tb, 64, 48)
            origin.audio_grid, origin._keyframes = grid, []
            origin.cache, origin.init_path = Path(tmp), Path(tmp) / "init.mp4"
            origin.audio_source, origin.mezz = Path(tmp) / "missing-audio", Path(tmp) / "missing-video"
            origin._segment_bytes = {}

            def encode(_mezz, _keys, frames, dest, _profile, _phases):
                self.assertEqual(frames, segments[-1].frames)
                dest.write_bytes(b"encoded")

            with patch.object(lib_origin, "encode_segment", side_effect=encode), \
                 patch.object(lib_origin, "rewrite_fragment", return_value=(b"init", b"avcc", b"video")) as rewrite, \
                 patch.object(lib_audio, "build_encoder_pcm", side_effect=AssertionError("empty PCM")), \
                 patch.object(lib_audio, "encode_kept_frames", side_effect=AssertionError("empty AAC")), \
                 patch.object(lib_audio, "mux_audio", side_effect=AssertionError("empty mux")), \
                 patch.object(origin, "_bind_init"), patch.object(origin, "_write_bound") as bind:
                body, _ = origin.produce(2)
                self.assertEqual(body, lib_origin.styp() + b"video")
                rewrite.assert_called_once_with(b"encoded", [250], segments[-1].out_pts, 3)
                bind.assert_called_once_with(origin.segment_path(2), body, "seg", 2)
                self.assertEqual(origin.last_provenance, [{"keep_range": 2, "seg": 2, "source_pts": 37231071}])
                origin.audio_grid[-1] = (103, 102)
                with self.assertRaises(lib_origin.RemovedRangeError):
                    origin.produce(2)
                origin.audio_grid[-1] = (102, 102)
                with patch.object(lib_origin, "range_index_for", side_effect=[2, None]):
                    with self.assertRaisesRegex(lib_origin.RemovedRangeError, "produced a removed frame"):
                        origin.produce(2)
                origin.ranges = ranges[:-1]
                with self.assertRaises(lib_origin.RemovedRangeError):
                    origin.produce(2)


class EmptyAudioMediaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.root = Path(cls.tmp.name)
        cls.source, cls.mezz = cls.root / "original.mp4", cls.root / "mezz.mp4"
        subprocess.run([
            "ffmpeg", "-v", "error", "-nostdin", "-y",
            "-f", "lavfi", "-i", "testsrc2=size=64x48:rate=120:duration=5",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=5",
            "-c:v", "libx264", "-threads", "2", "-bf", "0", "-g", "120",
            "-video_track_timescale", "30000", "-c:a", "aac", str(cls.source),
        ], check=True, timeout=30)
        mezzanine.build_mezzanine(cls.source, cls.mezz)
        lib_audio.build_audio_index(cls.source)
        lib_audio.prepare_presentation(cls.source)
        cls.addClassCleanup(lib_origin.reset_process_state)
        cls.addClassCleanup(lib_audio.reset_aac_pool)

    def test_final_empty_grid(self):
        self.check_timeline(False)

    def test_middle_empty_grid(self):
        self.check_timeline(True)

    def decode(self, path):
        result = subprocess.run([
            "ffmpeg", "-v", "error", "-xerror", "-nostdin", "-i", str(path),
            "-fps_mode", "passthrough", "-enc_time_base", "-1", "-f", "null", "-",
        ], capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertEqual(result.stderr, b"")

    def check_timeline(self, middle):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ranges = [{"start": 0, "end": 0.16}, {"start": 1, "end": 3}, {"start": 4, "end": 5 if middle else 4.005}]
            origin = lib_origin.Origin(self.mezz, self.source, root / "cache", ranges, lib_origin.sha256_file(self.source))
            if middle:
                tail = origin.segments[-1].frames
                groups = [s.frames for s in origin.segments[:-1]] + [tail[:1], tail[1:]]
                origin.segments = [lib_origin._segment(i, frames) for i, frames in enumerate(groups)]
                origin.audio_grid = lib_audio.assign_grid(origin.segments, origin.timeline)
                origin.playlist = lib_origin.playlist_text(origin.segments, origin.profile.timescale).encode()
            self.assertEqual([i for i, (j0, j1) in enumerate(origin.audio_grid) if j0 == j1], [2])
            self.assertEqual(sum(j1 - j0 for j0, j1 in origin.audio_grid) * lib_audio.FRAME, origin.timeline.samples)
            for i in [2, *[j for j in range(len(origin.segments)) if j != 2]]:
                origin.produce(i)
            init = origin.ensure_init()
            bodies = [origin.read_segment_for_download(i) for i in range(len(origin.segments))]
            audio_end = video_end = 0
            for i, (segment, body) in enumerate(zip(origin.segments, bodies, strict=True)):
                spans = lib_audio.fragment_track_spans(body)
                self.assertEqual(spans["video_tfdt"], video_end)
                self.assertEqual(spans["video_ticks"], segment.duration_ticks)
                video_end += segment.duration_ticks
                moof = next(b for b in lib_origin._iter_boxes(body, 0, len(body)) if b[3] == b"moof")
                mfhd = next(b for b in lib_origin._iter_boxes(body, moof[0] + moof[2], moof[0] + moof[1]) if b[3] == b"mfhd")
                self.assertEqual(int.from_bytes(body[mfhd[0] + 12:mfhd[0] + 16], "big"), i + 1)
                if i == 2:
                    self.assertIsNone(spans["audio_tfdt"])
                    self.assertEqual(spans["audio_samples"], 0)
                else:
                    expected = lib_audio.presentation_samples(segment.out_pts, origin.profile.timescale)
                    self.assertEqual(spans["audio_tfdt"], expected)
                    if middle and i == 3:
                        self.assertGreater(expected, audio_end)
                        self.assertLessEqual(expected - audio_end, lib_audio.FRAME)
                    else:
                        self.assertEqual(expected, audio_end)
                    audio_end = expected + spans["audio_samples"]
                self.assertEqual(origin._read_bound(origin.segment_path(i), "seg", i), body)
            self.assertLessEqual(abs(lib_audio.presentation_samples(video_end, origin.profile.timescale) - audio_end), lib_audio.FRAME)
            joined = root / "timeline.mp4"
            joined.write_bytes(init + b"".join(bodies))
            self.decode(joined)
            store = MemoryPublication()
            store.put_revision(RevisionRow("revempty01", "vidempty01", "intent", "sourceempty01", 1, "CURRENT"))
            revision = origin.cache_root / "revisions" / "revempty01"
            revision.mkdir(parents=True)
            (revision / "ranges.json").write_text(json.dumps(ranges))
            (revision / "namespace.txt").write_text(origin.rev)
            app = server.OriginApp(store, LocalObjectStore(root), origin.cache_root, b"g" * 32, b"s" * 32)
            path = "/internal/revisions/revempty01/artifact/seg/2.m4s"
            headers = {"x-cap-origin-service": service_auth.sign_request(b"s" * 32, "GET", path)}
            origin._unlink_bound(origin.segment_path(2))
            origin._segment_bytes.pop(2)
            with patch.object(app, "_origin_for", return_value=origin):
                response = app.handle("GET", path, headers)
            self.assertEqual(response[0], 200, response[1])
            self.assertEqual(response[1], bodies[2])
            self.assertEqual(response[3]["X-Cap-Namespace"], origin.namespace)
            self.assertIn(b"#EXTINF:0.008333333333,\nseg/2.m4s", origin.playlist)
            slot = lib_origin.EncodeSlot("vidempty01", "download:empty", "revempty01")
            try:
                server.remux_download(origin, slot)
            finally:
                slot.finish()
            download = origin.cache / "download.mp4"
            self.decode(download)
            probe = json.loads(subprocess.check_output([
                "ffprobe", "-v", "error", "-show_entries", "stream=codec_type,duration,nb_frames", "-of", "json", str(download),
            ], timeout=30))["streams"]
            video, audio = (next(s for s in probe if s["codec_type"] == kind) for kind in ("video", "audio"))
            self.assertEqual(int(video["nb_frames"]), sum(len(s.frames) for s in origin.segments))
            self.assertAlmostEqual(float(video["duration"]), video_end / origin.profile.timescale, places=5)
            self.assertLessEqual(abs(float(video["duration"]) - float(audio["duration"])), lib_audio.FRAME / lib_audio.SR)
            packets = []
            for path in (joined, download):
                packets.append(json.loads(subprocess.check_output([
                    "ffprobe", "-v", "error", "-show_packets", "-show_data_hash", "sha256",
                    "-show_entries", "packet=codec_type,pts,dts,data_hash", "-of", "json", str(path),
                ], timeout=30))["packets"])
            for kind in ("video", "audio"):
                tracks = [[p for p in rows if p["codec_type"] == kind] for rows in packets]
                self.assertEqual(tracks[0], tracks[1])
                expected_count = sum(len(s.frames) for s in origin.segments) if kind == "video" else origin.timeline.samples // lib_audio.FRAME + 1
                self.assertEqual(len(tracks[0]), expected_count)
            self.assertTrue(server._download_ready(origin, verify_hash=True))


if __name__ == "__main__":
    unittest.main()
