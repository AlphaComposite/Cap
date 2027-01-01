import json
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

import lib_audio
import lib_origin
import mezzanine
import server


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
        ) as runs:
            origin = self.prepare_origin(2)
        self.assertEqual(origin.pcm_decode, lib_audio.TIMESTAMPED_PCM)
        clock_runs = [
            call for call in runs.call_args_list
            if "asettb=1/sr,ashowinfo" in call.args[0] or "-xerror" in call.args[0]
        ]
        self.assertEqual(len(clock_runs), 2)
        for call in clock_runs:
            self.assertEqual(call.kwargs["timeout"], server.limits.timeout_for_duration(2))
        pcm = lib_audio.presentation_pcm_path(self.source, lib_audio.TIMESTAMPED_PCM)
        self.assertGreater(pcm.stat().st_size, 5 * lib_audio.SR * 8)
        self.assertLessEqual(pcm.stat().st_size, (2 * lib_audio.SR + lib_audio.TAIL_SILENCE_MAX) * 8)
