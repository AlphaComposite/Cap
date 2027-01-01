"""cap-ol0.9: audio ending a few ms before video must not break the final HLS segment (pads with silence)."""
import subprocess
import sys
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path
from unittest import mock

import av
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import lib_audio  # noqa: E402
import lib_origin  # noqa: E402
import mezzanine  # noqa: E402
import server  # noqa: E402
from index import probe  # noqa: E402


class ShortAudio(unittest.TestCase):
    def test_last_segment_builds_when_audio_ends_before_video(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        src = tmp / "original.mp4"
        subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
             "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=30:duration=3",
             "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=2.985",
             "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(src)],
            check=True,
        )
        mezz = tmp / "mezz.mp4"
        mezzanine.build_mezzanine(src, mezz, "shortaudio01")
        audio = lib_audio.audio_source_for(src, mezz)
        lib_audio.build_audio_index(audio)
        lib_audio.prepare_presentation(audio)
        pcm, _ = lib_audio.load_presentation(audio)
        built = probe(mezz)
        end = max(r.pts + max(r.dur, 0) for r in built.packets)
        self.assertLess(len(pcm), end / built.timescale * 48000, "fixture must have audio shorter than video")
        origin = lib_origin.Origin(mezz, audio, tmp / "cache", [{"start": 0, "end": end}], lib_origin.sha256_file(src))
        main_pcm = subprocess.check_output(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-i", str(audio),
             "-map", "0:a:0", "-vn", "-ac", "2", "-ar", "48000", "-f", "f32le", "-"],
            timeout=30,
        )
        self.assertEqual(pcm.tobytes(), main_pcm)
        self.assertIsNone(origin.pcm_decode)
        self.assertEqual(origin.encoder_hash, lib_origin.encoder_config_hash(origin.profile))
        for index in range(len(origin.segments)):
            self.assertGreater(len(origin.ensure(index)), 0, index)

    def test_large_overrun_still_fails(self) -> None:
        pcm = np.zeros((48000, 2), np.float32)
        with mock.patch.object(lib_audio, "load_presentation", return_value=(pcm, {})):
            tail = lib_audio._read_presentation(Path("x"), 47000, 49000)
            self.assertEqual(tail.shape, (2000, 2))
            self.assertFalse(tail[1000:].any())
            with self.assertRaises(RuntimeError):
                lib_audio._read_presentation(Path("x"), 0, 48000 + lib_audio.TAIL_SILENCE_MAX + 1)

    def test_midstream_gap_preserves_silence_and_post_gap_audio_in_export(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "original.mp4"
            mezz = root / "mezz.mp4"
            subprocess.run(
                ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=64x48:rate=30:duration=8",
                 "-f", "lavfi", "-i", "aevalsrc=0.25*sin(2*PI*(330*t+90*t*t))+0.12*sin(2*PI*(563*t+191*t*t)):s=48000:d=8",
                 "-af", "aselect=not(between(t\\,1\\,6.2))",
                 "-c:v", "libx264", "-bf", "0", "-c:a", "aac", str(source)],
                check=True, timeout=30,
            )
            mezzanine.build_mezzanine(source, mezz)
            lib_audio.build_audio_index(source)
            lib_audio.prepare_presentation(source)
            ranges = [{"start": 2, "end": 2.5}, {"start": 7, "end": 8}]
            cache = root / "cache"
            source_sha = lib_origin.sha256_file(source)
            origin = lib_origin.Origin(mezz, source, cache, ranges, source_sha)
            slot = lib_origin.EncodeSlot("gapvideo", "download:gap", "gaprevision")
            server.remux_download(origin, slot)

            def window(path: Path, start: float) -> np.ndarray:
                lo = round(start * lib_audio.SR)
                out = np.zeros(14400, dtype=np.float32)
                hi = lo + len(out)
                with av.open(str(path)) as media:
                    for frame in media.decode(audio=0):
                        pts = round(frame.pts * frame.time_base * lib_audio.SR)
                        if pts >= hi:
                            break
                        a, b = max(lo, pts), min(hi, pts + frame.samples)
                        if a < b:
                            out[a - lo:b - lo] = frame.to_ndarray()[0, a - pts:b - pts]
                return out

            download = origin.cache / "download.mp4"
            self.assertLess(float(np.max(np.abs(window(download, 0.1)))), 0.001)
            expected = window(source, 7.25)
            aligned, _ = lib_audio.load_presentation(source, lib_audio.TIMESTAMPED_PCM)
            post_gap = round(7.25 * lib_audio.SR)
            self.assertGreater(float(np.corrcoef(expected, aligned[post_gap:post_gap + len(expected), 0])[0, 1]), 0.99)
            margin = 2400
            kept = window(download, 0.75)[margin:-margin]
            start = int(np.argmax(np.correlate(expected, kept, mode="valid")))
            self.assertLessEqual(abs(start - margin), lib_audio.FRAME)
            self.assertGreater(float(np.std(kept)), 0.1)
            self.assertGreater(float(np.corrcoef(expected[start:start + len(kept)], kept)[0, 1]), 0.95)

            old_encoder = lib_origin.encoder_config_hash(origin.profile)
            old_rev = lib_origin.revision_content_hash(ranges, source_sha, old_encoder)
            old = lib_origin.Origin(mezz, source, cache, ranges, source_sha, expected_rev=old_rev)
            aligned_path = lib_audio.presentation_pcm_path(source, lib_audio.TIMESTAMPED_PCM)
            aligned_sha = lib_origin.sha256_file(aligned_path)
            aligned_path.unlink()
            lib_audio.presentation_meta_path(source, lib_audio.TIMESTAMPED_PCM).unlink()
            restored = lib_origin.Origin(mezz, source, cache, ranges, source_sha, expected_rev=origin.rev)
            self.assertIsNone(old.pcm_decode)
            self.assertEqual(old.encoder_hash, old_encoder)
            self.assertFalse((old.cache / "download.mp4").exists())
            self.assertNotEqual(old.namespace, origin.namespace)
            self.assertEqual(restored.namespace, origin.namespace)
            self.assertEqual(restored.pcm_decode, lib_audio.TIMESTAMPED_PCM)
            self.assertEqual(lib_origin.sha256_file(aligned_path), aligned_sha)

            uncut = lib_origin.Origin(mezz, source, cache, [{"start": 0, "end": 8}], source_sha)
            self.assertIsNotNone(server._uncut_download_timescale(uncut))
            server.remux_download(uncut, slot)
            whole = uncut.cache / "download.mp4"
            self.assertLess(float(np.max(np.abs(window(whole, 2)))), 0.001)
            self.assertGreater(float(np.corrcoef(expected, window(whole, 7.25))[0, 1]), 0.95)

    def test_timestamped_decode_drops_the_head_of_overlapping_audio(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "overlap.nut"
            subprocess.run(
                ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "aevalsrc=n/48000:s=48000:d=0.0853333",
                 "-af", "asetnsamples=n=1024,asetpts=PTS-if(gte(N\\,2048)\\,512\\,0)",
                 "-c:a", "pcm_f32le", str(source)],
                check=True, timeout=30,
            )
            lib_audio.prepare_presentation(source)
            lib_audio.prepare_presentation(source, decode=lib_audio.TIMESTAMPED_PCM, video_duration=Fraction(1))
            legacy, _ = lib_audio.load_presentation(source)
            aligned, _ = lib_audio.load_presentation(source, lib_audio.TIMESTAMPED_PCM)
            self.assertEqual(len(legacy), 4096)
            np.testing.assert_array_equal(aligned, np.concatenate((legacy[:2048], legacy[2560:])))


if __name__ == "__main__":
    unittest.main()
