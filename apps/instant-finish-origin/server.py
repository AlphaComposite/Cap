"""Private origin. Public /media grants, internal prepare, no source route."""
from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import re
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import BinaryIO
from urllib.parse import parse_qs, urlencode, urlparse

import grant as grant_mod
import lib_audio
import lib_origin
import limits
import service_auth
from mezzanine import MezzanineError, _A1_SLOT, build_mezzanine, load_source_bind
from publication import PublicationStore
from source_cache import MEZZ_FILES as SOURCE_MEZZ_FILES, RESTORED, SourceCache, SourceRestoreUnavailable
from storage import ObjectIdentity, ObjectStore, PresignedObjectStore, ShaIdentityCache, StorageError, atomic_write, private

MEDIA_RE = re.compile(
    r"^/media/(?P<video>[A-Za-z0-9_-]{8,64})/r/(?P<rev>[A-Za-z0-9_-]{8,128})/"
    r"(?P<kind>playlist\.m3u8|init\.mp4|seg/(?P<n>\d+)\.m4s|captions\.vtt|chapters\.json|thumbnail\.jpg|download\.mp4)$"
)
SOURCE_PREPARE_RE = re.compile(r"^/internal/sources/(?P<video>[A-Za-z0-9_-]{8,64})/prepare$")
SOURCE_PEAKS_RE = re.compile(r"^/internal/sources/(?P<video>[A-Za-z0-9_-]{8,64})/peaks$")
SOURCE_SELECT_RE = re.compile(r"^/internal/sources/(?P<video>[A-Za-z0-9_-]{8,64})/select-frames$")
SOURCE_MEZZ_RE = re.compile(
    r"^/internal/sources/(?P<video>[A-Za-z0-9_-]{8,64})/mezz/(?P<source>[a-f0-9]{32})/"
    r"(?P<sha>[a-f0-9]{64})/(?P<a1>[a-f0-9]{64})/(?P<name>[a-z0-9.-]+)$"
)
REVISION_PREPARE_RE = re.compile(r"^/internal/revisions/(?P<rev>[A-Za-z0-9_-]{8,128})/prepare$")
REVISION_DOWNLOAD_RE = re.compile(r"^/internal/revisions/(?P<rev>[A-Za-z0-9_-]{8,128})/download$")
REVISION_CAPTION_RE = re.compile(r"^/internal/revisions/(?P<rev>[A-Za-z0-9_-]{8,128})/captions$")
ARTIFACT_RE = re.compile(
    r"^/internal/revisions/(?P<rev>[A-Za-z0-9_-]{8,128})/artifact/"
    r"(?P<name>playlist\.m3u8|init\.mp4|seg/(?P<n>\d+)\.m4s|captions\.vtt|chapters\.json|thumbnail\.jpg)$"
)
SERVICE_HEADER = service_auth.SERVICE_HEADER
SIDE_CONTENT_TYPES = {"thumbnail.jpg": "image/jpeg", "captions.vtt": "text/vtt", "chapters.json": "application/json"}
SIDE_MAX_BYTES = 4 * 1024 * 1024
NO_STORE = "private, no-store"
REFERRER = "no-referrer"
_SAFE_LOG_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_SAFE_LOG_KIND = re.compile(
    r"^(?:playlist\.m3u8|init\.mp4|seg/[0-9]+\.m4s|captions\.vtt|chapters\.json|thumbnail\.jpg|download\.mp4)$"
)
_SAFE_LOG_REASON = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_SAFE_LOG_ROUTE = re.compile(r"[a-z]+(?:-[a-z]+)*")


def _log_failed(
    route: str,
    exc: BaseException | None = None,
    *,
    reason: str | None = None,
    decoded: int | None = None,
    **fields: str,
) -> None:
    try:
        if isinstance(reason, str):
            name = reason
        elif exc is not None:
            name = type(exc).__name__
        else:
            name = "Exception"
        if not isinstance(name, str) or _SAFE_LOG_REASON.fullmatch(name) is None:
            name = "Exception"
        if not isinstance(route, str) or _SAFE_LOG_ROUTE.fullmatch(route) is None:
            route = "dispatch"
        parts = [f"{route}-failed", name]
        for key, pattern in (("video", _SAFE_LOG_ID), ("rev", _SAFE_LOG_ID), ("kind", _SAFE_LOG_KIND)):
            value = fields.get(key)
            if isinstance(value, str) and pattern.fullmatch(value):
                parts.append(f"{key}={value}")
        if type(decoded) is int:
            parts.append(f"decoded={decoded}")
        sys.stderr.write(" ".join(parts) + "\n")
        sys.stderr.flush()
    except Exception:
        return


def _dispatch_failure_target(raw_path: str) -> tuple[str, dict[str, str]]:
    path = urlparse(raw_path).path
    media = MEDIA_RE.match(path)
    if media is not None:
        video, rev, kind = media.group("video"), media.group("rev"), media.group("kind")
        if video is None or rev is None or kind is None:
            return "dispatch", {}
        return "media", {"video": video, "rev": rev, "kind": kind}
    source = SOURCE_PREPARE_RE.match(path)
    if source is not None:
        video = source.group("video")
        if video is None:
            return "dispatch", {}
        return "source-prepare", {"video": video}
    peaks = SOURCE_PEAKS_RE.match(path)
    if peaks is not None:
        video = peaks.group("video")
        if video is None:
            return "dispatch", {}
        return "source-peaks", {"video": video}
    selected = SOURCE_SELECT_RE.match(path)
    if selected is not None:
        video = selected.group("video")
        if video is None:
            return "dispatch", {}
        return "frame-selection", {"video": video}
    revision = REVISION_PREPARE_RE.match(path)
    if revision is not None:
        rev = revision.group("rev")
        if rev is None:
            return "dispatch", {}
        return "revision-prepare", {"rev": rev}
    download = REVISION_DOWNLOAD_RE.match(path)
    if download is not None:
        rev = download.group("rev")
        if rev is None:
            return "dispatch", {}
        return "revision-download", {"rev": rev}
    artifact = ARTIFACT_RE.match(path)
    if artifact is not None:
        rev, kind = artifact.group("rev"), artifact.group("name")
        if rev is None or kind is None:
            return "dispatch", {}
        return "artifact", {"rev": rev, "kind": kind}
    return "dispatch", {}


def _log_dispatch_failure(raw_path: str, exc: BaseException) -> None:
    try:
        try:
            route, fields = _dispatch_failure_target(raw_path)
        except Exception:
            route, fields = "dispatch", {}
        _log_failed(
            route,
            exc,
            video=fields.get("video", ""),
            rev=fields.get("rev", ""),
            kind=fields.get("kind", ""),
        )
    except Exception:
        return


class DownloadJob:
    def __init__(self) -> None:
        self.thread: threading.Thread | None = None
        self.failed = False
        self.busy = False
        self.restore_failed = False
        self.reported = False


def _lower_child_priority() -> None:
    try:
        os.nice(10)
    except OSError:
        return


def _slot_cancelled(slot: lib_origin.EncodeSlot) -> None:
    if slot.cancelled.is_set() or lib_origin.foreign_encode_active(slot.video_id, slot):
        raise lib_origin.EncodeCancelled(slot.reason or "cancelled")


class DownloadYield(Exception):
    pass


def _yield_to_playback(origin: lib_origin.Origin, slot: lib_origin.EncodeSlot, current: Callable[[], bool] | None = None) -> None:
    if current is not None and not current():
        slot.cancel("superseded")
    _slot_cancelled(slot)
    if origin.playback_waiting():
        raise DownloadYield()


def _uncut_download_timescale(origin: lib_origin.Origin) -> int | None:
    if len(getattr(origin, "ranges", ())) != 1:
        return None
    tb = origin.profile.timescale
    if isinstance(tb, bool) or not isinstance(tb, int) or tb <= 0:
        return None
    # The default 1000 Hz movie clock rounds AAC edit endpoints; preserve both sample grids.
    movie_ts = math.lcm(tb, lib_audio.SR)
    if movie_ts > 2_147_483_647 or not origin.ticks or len(origin.ticks) != len(origin.durs):
        return None
    end = lib_origin.source_end_ticks(origin.ticks, origin.durs)
    keep = origin.ranges[0]
    if float(keep["start"]) != 0 or not math.isfinite(float(keep["end"])) or float(keep["end"]) < end / tb:
        return None
    sha, probed, _, _, _, _ = lib_origin.cached_mezz_index(origin.mezz)
    if sha != origin.mezz_sha256 or probed.timescale != tb or probed.has_b_frames or len(probed.packets) != len(origin.ticks):
        return None
    index = 0
    cursor = 0
    for segment_index, segment in enumerate(origin.segments):
        if segment.index != segment_index or segment.out_pts != cursor or not segment.frames:
            return None
        start = cursor
        for frame in segment.frames:
            if index >= len(origin.ticks):
                return None
            pts, dur = origin.ticks[index], origin.durs[index]
            packet = probed.packets[index]
            if (dur <= 0 or pts != cursor or packet.pts != pts or packet.dur != dur
                    or frame != lib_origin.FrameRec(index, pts, dur, 0, pts)):
                return None
            cursor += dur
            index += 1
        if segment.duration_ticks != cursor - start:
            return None
    return movie_ts if index == len(origin.ticks) and cursor == end else None


def _encode_uncut_download(origin: lib_origin.Origin, slot: lib_origin.EncodeSlot, current: Callable[[], bool] | None,
                           pcm_path: Path, dest: Path, movie_ts: int) -> None:
    deadline = time.monotonic() + limits.timeout_for_duration(origin.timeline.samples / lib_audio.SR)
    with os.fdopen(os.open(pcm_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
        for lo in range(0, origin.timeline.samples, lib_audio.SR):
            _yield_to_playback(origin, slot, current)
            if time.monotonic() >= deadline:
                raise limits.InputRejected("subprocess timeout")
            pcm, _ = lib_audio.assemble_cut(
                origin.audio_source, origin.timeline, lo, min(lo + lib_audio.SR, origin.timeline.samples),
                decode=origin.pcm_decode,
            )
            stream.write(pcm.tobytes())
            del pcm
    _yield_to_playback(origin, slot, current)
    with os.fdopen(os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb"):
        pass
    proc = subprocess.Popen(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
            "-i", str(origin.mezz), "-f", "f32le", "-ar", str(lib_audio.SR), "-ac", "2", "-i", str(pcm_path),
            "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", "aac", "-b:a", lib_audio.AUDIO_BITRATE,
            *lib_audio.AAC_ENCODER_ARGS, "-video_track_timescale", str(origin.profile.timescale),
            "-movie_timescale", str(movie_ts), "-movflags", "+faststart", str(dest),
        ],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, preexec_fn=_lower_child_priority,
    )
    try:
        while True:
            _yield_to_playback(origin, slot, current)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise limits.InputRejected("subprocess timeout")
            try:
                code = proc.wait(timeout=min(0.1, remaining))
                break
            except subprocess.TimeoutExpired:
                continue
        if code:
            raise RuntimeError("download remux failed")
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)


def _download_identity(info: os.stat_result, digest: str) -> tuple:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, digest)


def _download_ready(origin: lib_origin.Origin, *, verify_hash: bool = True) -> bool:
    body = _open_download(origin, verify_hash=verify_hash)
    if body is None:
        return False
    body.close()
    return True


def _open_download(origin: lib_origin.Origin, *, verify_hash: bool = False) -> StreamedBody | None:
    dest = origin.cache / "download.mp4"
    side = lib_origin.sidecar_path(dest)
    stream = None
    try:
        if side.is_symlink() or not side.is_file():
            return None
        fd = os.open(dest, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            stream = os.fdopen(fd, "rb")
        except BaseException:
            os.close(fd)
            raise
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            return None
        record = json.loads(side.read_text())
        size = info.st_size
        valid = (isinstance(record, dict) and size >= 8
                and record.get("namespace") == origin.namespace
                and record.get("size") == size
                and _sha64(record.get("sha256", "")))
        if not valid:
            return None
        identity = _download_identity(info, record["sha256"])
        verified = getattr(origin, "_verified_download_identity", None)
        if not verify_hash and verified is not None:
            if identity != verified:
                return None
        else:
            if (record["sha256"] != hashlib.file_digest(stream, "sha256").hexdigest()
                    or identity != _download_identity(os.fstat(stream.fileno()), record["sha256"])):
                return None
            setattr(origin, "_verified_download_identity", identity)
        body = StreamedBody(dest, stream, identity)
        stream = None
        return body
    except (OSError, ValueError):
        return None
    finally:
        if stream is not None:
            stream.close()


def remux_download(origin: lib_origin.Origin, slot: lib_origin.EncodeSlot, current: Callable[[], bool] | None = None) -> None:
    dest = origin.cache / "download.mp4"
    if _download_ready(origin):
        return
    ident = f"{os.getpid()}-{threading.get_ident()}"
    movie_ts = _uncut_download_timescale(origin)
    tmp_in = dest.with_name(f".download-in-{ident}.{'f32le' if movie_ts is not None else 'mp4'}")
    tmp_out = dest.with_name(f".download-out-{ident}.mp4")
    try:
        if movie_ts is not None:
            _encode_uncut_download(origin, slot, current, tmp_in, tmp_out, movie_ts)
        else:
            with tmp_in.open("wb") as stream:
                _yield_to_playback(origin, slot, current)
                init = origin.read_init_for_download()
                stream.write(init)
                del init
                for index in range(len(origin.segments)):
                    _yield_to_playback(origin, slot, current)
                    segment = _without_styp(origin.read_segment_for_download(index))
                    stream.write(segment)
                    del segment
                _yield_to_playback(origin, slot, current)
            os.chmod(tmp_in, 0o600)
            tail_timing = []
            if any(j0 == j1 for j0, j1 in getattr(origin, "audio_grid", ())):
                last_packet = sum(len(segment.frames) for segment in origin.segments) - 1
                last_duration = origin.segments[-1].frames[-1].dur
                # FFmpeg 5 reports a guessed final packet duration, not the rewritten trun duration.
                tail_timing = ["-bsf:v", f"setts=duration='if(eq(N,{last_packet}),{last_duration},DURATION)'"]
            result = limits.run_cmd(
                [
                    "ffmpeg",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-nostdin",
                    "-y",
                    "-i",
                    str(tmp_in),
                    "-c",
                    "copy",
                    *tail_timing,
                    "-movflags",
                    "+faststart",
                    str(tmp_out),
                ],
                limits.FFMPEG_TIMEOUT_S,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
                preexec_fn=_lower_child_priority,
            )
            if result.returncode:
                raise RuntimeError("download remux failed")
        if not tmp_out.is_file() or tmp_out.stat().st_size < 8:
            raise RuntimeError("download remux failed")
        record = {"namespace": origin.namespace, "size": tmp_out.stat().st_size, "sha256": lib_origin.sha256_file(tmp_out)}
        _yield_to_playback(origin, slot, current)
        os.chmod(tmp_out, 0o600)
        os.replace(tmp_out, dest)
        private(dest)
        atomic_write(lib_origin.sidecar_path(dest), json.dumps(record, sort_keys=True).encode(), sync=False)
        setattr(origin, "_verified_download_identity", None)
    finally:
        for path in (tmp_in, tmp_out):
            if path.exists():
                path.unlink()


def _peaks_source_duration(body: object) -> float | None:
    if not isinstance(body, dict) or "sourceDuration" not in body:
        return None
    try:
        return lib_audio.peaks_source_window(body["sourceDuration"])
    except RuntimeError as exc:
        raise ValueError("bad duration") from exc


class OriginApp:
    def __init__(
        self,
        store: PublicationStore,
        objects: ObjectStore,
        cache: Path,
        grant_secret: bytes | list[tuple[str, bytes]],
        service_token: bytes,
        *,
        now=None,
        before_send=None,
        max_inflight: int | None = None,
    ) -> None:
        if isinstance(grant_secret, (bytes, bytearray)):
            grant_keys = [("k1", bytes(grant_secret))]
        else:
            grant_keys = [(kid, bytes(secret)) for kid, secret in grant_secret]
        if not grant_keys or any(len(secret) < 32 for _, secret in grant_keys) or len(service_token) < 32:
            raise RuntimeError("refusing short origin secrets")
        if any(hmac_equal(secret, service_token) for _, secret in grant_keys):
            raise RuntimeError("grant secret and service token must differ")
        self.store = store
        self.objects = objects
        self.cache = cache
        self.cache.mkdir(mode=0o700, parents=True, exist_ok=True)
        private(self.cache)
        self.grant_keys = grant_keys
        self.grant_secret = grant_keys[0][1]
        self.service_secret = service_token
        self.now = now or (lambda: int(time.time()))
        self.before_send = before_send
        self.max_inflight = limits.MAX_INFLIGHT if max_inflight is None else max_inflight
        self._origins: dict[str, tuple[lib_origin.Origin, float]] = {}
        self._lock = threading.Lock()
        self._prepare_locks: dict[str, threading.Lock] = {}
        self.source_cache = SourceCache(self)
        self._downloads: dict[str, DownloadJob] = {}
        self._download_lock = threading.Lock()
        self.download_gate: Callable[[], None] | None = None
        self.download_builds = 0
        self._sha_cache = ShaIdentityCache(limits.SHA_CACHE_MAX)
        self._sha_ident: dict[str, tuple[ObjectIdentity, float]] = {}
        self._validated: dict[str, float] = {}
        self.sha_hashes = 0
        self.sha_hits = 0
        self.timings: list[tuple[float, dict]] = []
        self.source_cache.recover(startup=True)

    def handle(self, method: str, raw_path: str, headers) -> tuple[int, bytes | StreamedBody, str, dict[str, str]]:
        if method not in {"GET", "HEAD", "POST"}:
            return self._text(405, b"method")
        parsed = urlparse(raw_path)
        path = parsed.path
        if ".." in path or path.startswith("/media/") and "source" in path:
            return self._text(404, b"not found")
        if path in {"/source", "/result.mp4"} or path.endswith("/result.mp4") or "/source/" in path:
            return self._text(404, b"not found")
        if path == "/health":
            return self._json(200, {"ok": True})
        try:
            if path.startswith("/internal/"):
                return self._internal(method, path, headers)
            match = MEDIA_RE.match(path)
            if match is None:
                return self._text(404, b"not found")
            return self._media(method, match, parse_qs(parsed.query), headers)
        except SourceRestoreUnavailable:
            return self._restore_unavailable()

    def _restore_unavailable(self) -> tuple[int, bytes, str, dict[str, str]]:
        status, body, content_type, extra = self._json(503, {"error": "source_cache_restore_unavailable"})
        extra["Retry-After"] = limits.RETRY_AFTER_S
        return status, body, content_type, extra

    def _internal(self, method: str, path: str, headers) -> tuple[int, bytes | StreamedBody, str, dict[str, str]]:
        body = headers.get("_body") or b""
        if isinstance(body, str):
            body = body.encode()
        presented = ""
        wanted = SERVICE_HEADER.lower()
        for key, value in headers.items():
            if str(key).lower() == wanted:
                presented = value if isinstance(value, str) else str(value)
                break
        if not service_auth.verify_request(
            self.service_secret,
            presented,
            method,
            path,
            body,
            now=int(self.now()),
        ):
            return self._text(401, b"unauthorized")
        artifact = ARTIFACT_RE.match(path)
        if artifact and method in {"GET", "HEAD"}:
            return self._internal_artifact(artifact)
        download = REVISION_DOWNLOAD_RE.match(path)
        if download and method in {"GET", "HEAD"}:
            return self._internal_download(download.group("rev"))
        mezz = SOURCE_MEZZ_RE.fullmatch(path)
        if mezz and method == "GET":
            status, response, content_type, extra = self._internal_source_mezz(mezz)
            if status == 404:
                extra["X-Cap-Mezz-Route"] = "1"
            return status, response, content_type, extra
        if method != "POST":
            return self._text(405, b"method")
        source = SOURCE_PREPARE_RE.match(path)
        if source:
            return self._prepare_source(source.group("video"), headers)
        peaks = SOURCE_PEAKS_RE.match(path)
        if peaks:
            return self._prepare_peaks(peaks.group("video"), headers)
        selected = SOURCE_SELECT_RE.match(path)
        if selected:
            return self._select_frames(selected.group("video"), headers)
        revision = REVISION_PREPARE_RE.match(path)
        if revision:
            return self._prepare_revision(revision.group("rev"), headers)
        download = REVISION_DOWNLOAD_RE.match(path)
        if download:
            try:
                payload = json.loads(body or b"{}")
                automatic = payload.get("automatic", False)
                if type(automatic) is not bool:
                    return self._text(400, b"bad request")
            except (json.JSONDecodeError, AttributeError):
                return self._text(400, b"bad request")
            return self._request_download(download.group("rev"), automatic=automatic)
        caption = REVISION_CAPTION_RE.match(path)
        if caption:
            return self._write_captions(caption.group("rev"), headers)
        return self._text(404, b"not found")

    def _select_frames(self, video_id: str, headers) -> tuple[int, bytes, str, dict[str, str]]:
        try:
            body = json.loads(headers.get("_body") or b"{}")
        except json.JSONDecodeError:
            return self._text(400, b"bad request")
        if not isinstance(body, dict) or str(body.get("videoId") or "") != video_id:
            return self._text(400, b"bad request")
        source_id = body.get("sourceId")
        expected_sha = body.get("sourceSha256")
        a1 = body.get("a1Digest")
        index_id = body.get("indexId")
        parsed = _bounded_keep_ranges(body.get("keepRanges"))
        if (
            not isinstance(source_id, str)
            or not source_id
            or len(source_id) > 4096
            or not _sha64(expected_sha)
            or not _sha64(a1)
            or not isinstance(index_id, str)
            or not index_id
            or len(index_id) > 128
            or parsed is None
        ):
            return self._text(400, b"bad request")
        cache_id = self._cache_id(video_id, source_id)
        with self.source_cache.use(video_id, cache_id, sha=expected_sha):
            try:
                mezz, _original, cached_sha = self._source_files(
                    video_id, source_id, expected_sha, cache_id=cache_id
                )
            except (
                lib_origin.MezzanineRequired,
                lib_origin.CacheIntegrityError,
                MezzanineError,
            ):
                return self._text(409, b"source mismatch")
            if mezz.parent.name != cache_source_id(source_id):
                key = self._remembered_key(video_id)
                if not key:
                    return self._text(409, b"source mismatch")
                try:
                    ready_id = json.dumps(
                        {"v": 1, "key": key, "sha256": cached_sha,
                         **_probe_source(_original, load_source_bind(mezz))},
                        sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                    )
                except (OSError, ValueError, TypeError, KeyError, MezzanineError):
                    return self._text(409, b"source mismatch")
                if source_id != ready_id:
                    return self._text(409, b"source mismatch")
            try:
                mezz_sha, probed, ticks, _durs, _keyframes, _prep = lib_origin.cached_mezz_index(mezz)
            except Exception:
                _log_failed("frame-selection", reason="IndexUnavailable", video=video_id)
                return self._text(409, b"source mismatch")
        timescale = getattr(probed, "timescale", None)
        if (
            mezz_sha != a1
            or index_id != mezz_sha
            or not isinstance(timescale, int)
            or isinstance(timescale, bool)
            or timescale <= 0
        ):
            return self._text(409, b"source mismatch")
        try:
            selected = lib_origin.select_renderable_keeps(list(ticks), parsed, timescale)
        except RuntimeError:
            return self._text(400, b"selection empty")
        indexes: list[int] = []
        echoed: list[dict] = []
        cursor = 0
        for item in selected:
            found = next(
                (
                    index
                    for index in range(cursor, len(parsed))
                    if parsed[index]["start"] == item["start"]
                    and parsed[index]["end"] == item["end"]
                ),
                None,
            )
            if found is None:
                return self._text(500, b"unavailable")
            indexes.append(found)
            echoed.append({"start": parsed[found]["start"], "end": parsed[found]["end"]})
            cursor = found + 1
        if not indexes:
            return self._text(400, b"selection empty")
        return self._json(
            200,
            {
                "a1Digest": a1,
                "indexId": index_id,
                "keepIndexes": indexes,
                "keepRanges": echoed,
                "sourceId": source_id,
                "sourceSha256": cached_sha,
                "timescale": timescale,
            },
        )

    def _source_prepare_lock(self, cache_id: str) -> threading.Lock:
        with self._lock:
            found = self._prepare_locks.get(cache_id)
            if found is None:
                found = threading.Lock()
                self._prepare_locks[cache_id] = found
            return found

    def _internal_source_mezz(self, match: re.Match) -> tuple[int, bytes | StreamedBody, str, dict[str, str]]:
        video_id, source_id, sha, a1, name = match.groups()
        if name not in SOURCE_MEZZ_FILES:
            return self._text(404, b"not found")
        self.source_cache.note_use(video_id)
        unavailable = self._text(409, b"prepared source unavailable")
        streams: dict[str, BinaryIO] = {}
        try:
            cache_id = _safe(self._cache_id(video_id, source_id))
            root = self.cache / "sources" / cache_id
            lock = self._source_prepare_lock(cache_id)
            if not lock.acquire(blocking=False):
                return unavailable
            try:
                if self._cache_id(video_id, source_id) != cache_id:
                    return unavailable
                directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    identities = {}
                    for filename in SOURCE_MEZZ_FILES:
                        fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                        try:
                            stream = os.fdopen(fd, "rb")
                        except BaseException:
                            os.close(fd)
                            raise
                        streams[filename] = stream
                        info = os.fstat(stream.fileno())
                        if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
                            return unavailable
                        identities[filename] = _download_identity(info, "")
                finally:
                    os.close(directory)
            finally:
                lock.release()
            self.source_cache.touch_source(root)
            mezz = root / "mezz.mp4"
            bind_bytes = streams["mezz.source-bind.json"].read(4097)
            if len(bind_bytes) > 4096:
                return unavailable
            bind = load_source_bind(mezz, data=bind_bytes)
            if not isinstance(bind, dict) or bind.get("source_sha256") != sha or bind.get("mezz_sha256") != a1:
                return unavailable
            lib_origin.load_keyframes(
                mezz, a1,
                index_bytes=streams["mezz.keyframes.json"].read(),
                prep_bytes=streams["mezz.prep.json"].read(),
            )
            ticks, durs = lib_origin.load_frames(mezz, data=streams["mezz.frames.json"].read())
            lib_origin.source_end_ticks(ticks, durs)
            snapshot = hashlib.sha256(repr(identities).encode()).hexdigest()
            body = StreamedBody(root / name, streams.pop(name), identities[name])
            return 200, body, "video/mp4" if name == "mezz.mp4" else "application/json", {
                "Cache-Control": NO_STORE,
                "X-Cap-Mezz-Snapshot": snapshot,
            }
        except FileNotFoundError:
            return unavailable if streams else self._text(404, b"not found")
        except (OSError, ValueError, LookupError, TypeError, AttributeError, RuntimeError):
            return unavailable
        finally:
            for stream in streams.values():
                stream.close()

    def _prepare_peaks(self, video_id: str, headers) -> tuple[int, bytes, str, dict[str, str]]:
        try:
            body = json.loads(headers.get("_body") or b"{}")
            source_id = str(body["sourceId"])
            key = str(body["sourceKey"])
            expected = str(body["sourceSha256"])
            revision_id = body.get("revisionId")
            source_duration = _peaks_source_duration(body)
        except (json.JSONDecodeError, KeyError, TypeError, ValueError):
            return self._text(400, b"bad request")
        if (
            not source_id
            or len(source_id) > 4096
            or not _sha64(expected)
            or not self._admit_prepare_key(video_id, key, original_prepare=False)
        ):
            if not self._admit_prepare_key(video_id, key, original_prepare=False):
                return self._json(409, {"error": "source_key_mismatch"})
            return self._text(400, b"bad request")
        row = self.store.source(video_id)
        if row is None or row.sha256 != expected:
            return self._json(409, {"error": "source_key_mismatch"})
        if revision_id is not None:
            if not isinstance(revision_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", revision_id):
                return self._text(400, b"bad request")
            return self._revision_peaks(video_id, revision_id, key, expected, source_duration)
        cache_id = cache_source_id(source_id)
        with self.source_cache.use(video_id, cache_id, key=key, sha=expected) as root:
            if (root / RESTORED).is_file():
                return self._peaks_locked(video_id, cache_id, key, expected, source_duration, root / "original.mp4")
            try:
                with self._source_prepare_lock(cache_id):
                    return self._peaks_locked(video_id, cache_id, key, expected, source_duration)
            finally:
                self.source_cache.touch_source(root)

    def _revision_peaks(
        self, video_id: str, revision_id: str, key: str, expected: str, source_duration: float | None,
    ) -> tuple[int, bytes, str, dict[str, str]]:
        revision = self.store.revision(revision_id)
        publication = self.store.publication(video_id)
        if (
            revision is None or revision.video_id != video_id or revision.state not in {"CURRENT", "READY"}
            or publication is None or publication.current_revision_id != revision_id
            or publication.current_generation != revision.generation
        ):
            return self._text(404, b"not found")
        try:
            bound = _namespace(self.cache, revision_id)
            if not bound:
                return self._text(404, b"not found")
            ranges = json.loads((self.cache / "revisions" / revision_id / "ranges.json").read_text())
            cache_id = self._cache_id(video_id, revision.source_id)
            with self.source_cache.use(video_id, cache_id, key=key, sha=expected), self._source_prepare_lock(cache_id):
                origin = self._origin_for(video_id, revision.source_id, ranges, expected, key, revision_id)
                if origin.rev != bound:
                    return self._json(409, {"error": "intent_mismatch"})
                original = origin.mezz.with_name("original.mp4")
                decode = origin.pcm_decode if original == origin.audio_source else None
                return self._peaks_locked(
                    video_id, cache_id, key, expected, source_duration, original, decode=decode, revision_id=revision_id,
                )
        except SourceRestoreUnavailable:
            raise
        except (FileNotFoundError, lib_origin.MezzanineRequired):
            return self._text(404, b"not found")
        except Exception as exc:
            _log_failed("revision-peaks", exc, video=video_id, rev=revision_id)
            return self._text(500, b"unavailable")

    def _peaks_locked(
        self,
        video_id: str,
        cache_id: str,
        key: str,
        expected: str,
        source_duration: float | None = None,
        original: Path | None = None,
        *,
        decode: str | None = None,
        revision_id: str | None = None,
    ) -> tuple[int, bytes, str, dict[str, str]]:
        try:
            original = original if original is not None else self._materialize_original(cache_id, key)
            file_sha = lib_origin.sha256_file(original)
            if file_sha != expected:
                return self._json(409, {"error": "source_key_mismatch"})
            dest = lib_audio.presentation_pcm_path(original, decode)
            meta = lib_audio.presentation_meta_path(original, decode)
            if decode is None and (not dest.is_file() or not meta.is_file()):
                status = lib_audio.audio_track_status(original)
                if status == "absent":
                    return self._peaks_body(file_sha, "none", lib_audio.encode_no_audio_peaks(file_sha), revision_id)
                with _A1_SLOT:
                    lib_audio.prepare_presentation(original)
            peaks = lib_audio.reduce_presentation_peaks(
                original, file_sha, source_duration=source_duration, decode=decode
            )
        except lib_audio.AudioRejected:
            return self._json(409, {"error": "audio_rejected"})
        except limits.InputRejected:
            return self._text(400, b"bad media")
        except Exception as exc:
            _log_failed("source-peaks", exc, video=video_id)
            return self._text(500, b"unavailable")
        return self._peaks_body(file_sha, "peaks", peaks, revision_id)

    def _peaks_body(
        self, source_sha: str, audio: str, peaks: bytes, revision_id: str | None,
    ) -> tuple[int, bytes, str, dict[str, str]]:
        if (
            len(peaks) < lib_audio.PEAKS_HEADER_BYTES
            or len(peaks) > lib_audio.PEAKS_HEADER_BYTES + lib_audio.PEAKS_MAX_PAIR_COUNT * 2
        ):
            return self._text(413, b"too large")
        encoded = base64.b64encode(peaks).decode("ascii")
        return self._json(
            200,
            {
                "audio": audio,
                "peaks": encoded,
                "peaksSha256": hashlib.sha256(peaks).hexdigest(),
                "sourceSha256": source_sha,
                **({"revisionId": revision_id} if revision_id is not None else {}),
            },
        )

    def _prepare_source(self, video_id: str, headers) -> tuple[int, bytes, str, dict[str, str]]:
        """POST /internal/sources/{videoId}/prepare.

        Call this when the upload lands so the A1 mezzanine, packet index, and
        presentation PCM exist before the editor opens. Editor-open still calls
        this endpoint and builds A1 only when the mezzanine or its source bind
        is missing.
        """
        try:
            body = json.loads(headers.get("_body") or b"{}")
            source_id = str(body["sourceId"])
            key = str(body["sourceKey"])
        except (json.JSONDecodeError, KeyError, TypeError):
            return self._text(400, b"bad request")
        cache_id = cache_source_id(source_id)
        if not self._admit_prepare_key(video_id, key):
            return self._json(409, {"error": "source_key_mismatch"})
        # Overlapping editor opens share one build temp. Publishing a mezz before its
        # bind exists made the next open treat a corrupt file as ready and return 409.
        with self.source_cache.use(video_id, cache_id, key=key) as root:
            if (root / RESTORED).is_file():
                return self._prepare_restored_source(video_id, cache_id, source_id, key, root)
            try:
                with self._source_prepare_lock(cache_id):
                    if not self._admit_prepare_key(video_id, key):
                        return self._json(409, {"error": "source_key_mismatch"})
                    scope = nullcontext()
                    if key.endswith("/result.mp4") and isinstance(self.objects, PresignedObjectStore):
                        scope = self.objects.prepare_original(
                            video_id, key, lambda: self._admit_prepare_key(video_id, key)
                        )
                    with scope:
                        return self._prepare_source_locked(video_id, cache_id, source_id, key)
            except StorageError:
                return self._json(409, {"error": "source_key_mismatch"})
            finally:
                self.source_cache.touch_source(root)

    def _admit_prepare_key(self, video_id: str, key: str, *, original_prepare: bool = True) -> bool:
        if key.lower().endswith("result.mp4"):
            return bool(original_prepare and self.store.active_original_prepare(video_id, key))
        row = self.store.source(video_id)
        if row is None or not row.live_key:
            return False
        if key == row.live_key:
            return True
        if (row.relocation_state or "").upper() != "LIVE":
            return False
        if not key.startswith("private/source/") or ".." in key:
            return False
        staged = self.store.staged_source(video_id, key)
        if staged is None or staged.state not in {"COPIED", "POINTER", "PURGED"}:
            return False
        return (
            staged.new_key == key
            and staged.old_key == row.live_key
            and staged.sha256 == row.sha256
            and len(staged.sha256) == 64
        )

    def _recorded_live_key(self, video_id: str) -> str | None:
        row = self.store.source(video_id)
        if row is None or not row.live_key:
            return None
        return row.live_key

    def _bound_mezzanine(self, original: Path, mezz: Path, bind_path: Path, video_id: str = "") -> dict | None:
        if not mezz.is_file() or not bind_path.is_file():
            build_mezzanine(original, mezz, video_id)
        bind = load_source_bind(mezz)
        if bind["source_sha256"] == lib_origin.sha256_file(original):
            return bind
        build_mezzanine(original, mezz, video_id)
        bind = load_source_bind(mezz)
        if bind["source_sha256"] != lib_origin.sha256_file(original):
            return None
        return bind

    def _prepare_source_locked(
        self, video_id: str, cache_id: str, source_id: str, key: str
    ) -> tuple[int, bytes, str, dict[str, str]]:
        try:
            # Capture identity before GET: copy may journal COPIED as GET finishes.
            # No original HEAD is allowed after that gate closes.
            identity = self.objects.head(key) if key.endswith("/result.mp4") else None
            original = (self._materialize_original(cache_id, key, identity=identity) if identity is not None
                        else self._materialize_original(cache_id, key))
            rejected = _reject_bad_media(original)
            if rejected:
                return self._text(400, b"bad media")
            mezz = original.with_name("mezz.mp4")
            bind_path = mezz.with_suffix(".source-bind.json")
            bind = self._bound_mezzanine(original, mezz, bind_path, video_id)
            if bind is None:
                _log_failed("source-prepare", reason="MezzanineUnbound", video=video_id)
                return self._text(500, b"unavailable")
            self._remember_sha(key, bind["source_sha256"], identity=identity)
            audio = lib_audio.audio_source_for(original, mezz)
            lib_audio.build_audio_index(audio)
            lib_audio.prepare_presentation(audio)
            warm = lib_origin.warm_for_source(cache_id, mezz, audio)
            self._remember_source(video_id, cache_id, key)
            probed = _probe_source(original, bind)
        except limits.InputRejected:
            return self._text(400, b"bad media")
        except lib_audio.AudioRejected:
            return self._json(409, {"error": "audio_rejected"})
        except (StorageError, MezzanineError, lib_origin.MezzanineRequired):
            return self._json(409, {"error": "mezzanine_required"})
        except Exception as exc:
            _log_failed("source-prepare", exc, video=video_id)
            return self._text(500, b"unavailable")
        return self._prepared_source(source_id, key, bind, probed, warm)

    def _prepare_restored_source(
        self, video_id: str, cache_id: str, source_id: str, key: str, root: Path,
    ) -> tuple[int, bytes, str, dict[str, str]]:
        original, mezz = root / "original.mp4", root / "mezz.mp4"
        try:
            live = self.store.source(video_id)
            restored = json.loads((root / RESTORED).read_text())
            bind = load_source_bind(mezz)
            if (live is None or live.live_key != key or restored != {"liveKey": key, "sha256": live.sha256}
                    or bind["source_sha256"] != live.sha256):
                raise ValueError("restored source identity changed")
            audio = lib_audio.audio_source_for(original, mezz)
            warm = lib_origin.warm_for_source(cache_id, mezz, audio)
            self._remember_source(video_id, cache_id, key)
            return self._prepared_source(source_id, key, bind, _probe_source(original, bind), warm)
        except Exception as exc:
            raise SourceRestoreUnavailable("restored source unavailable") from exc

    def _prepared_source(
        self, source_id: str, key: str, bind: dict, probed: dict, warm: dict,
    ) -> tuple[int, bytes, str, dict[str, str]]:
        ttl = float(os.environ.get("ORIGIN_WARM_TTL_S", "600"))
        expires = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + ttl))
        payload = {
            "a1Digest": bind["mezz_sha256"],
            "audioPolicy": "prepared",
            "codec": probed["codec"],
            "frameMode": probed["frameMode"],
            "hasBFrames": False,
            "indexId": bind["mezz_sha256"],
            "keyed": "source",
            "ready": True,
            "sha256": bind["source_sha256"],
            "sourceId": source_id,
            "sourceKey": key,
            "timebase": probed["timebase"],
            "timescale": bind["timescale"],
            "warmExpiresAt": expires,
            "warmMs": warm.get("total_ms"),
        }
        return self._json(200, payload)

    def _prepare_revision(self, revision_id: str, headers) -> tuple[int, bytes, str, dict[str, str]]:
        try:
            body = json.loads(headers.get("_body") or b"{}")
            video_id = str(body["videoId"])
            ranges = list(body["keepRanges"]) if body.get("keepRanges") is not None else list(body["editSpec"]["keepRanges"])
            source_id = str(body["sourceId"])
            if not isinstance(ranges, list) or not ranges or len(ranges) > limits.MAX_KEEP_RANGES:
                return self._text(400, b"bad request")
        except (json.JSONDecodeError, KeyError, TypeError):
            return self._text(400, b"bad request")
        row = self.store.revision(revision_id)
        if row is None or row.video_id != video_id:
            return self._text(404, b"not found")
        namespace = _namespace(self.cache, revision_id)
        if not namespace and (row.state in {"CURRENT", "PUBLISHING", "SUPERSEDED", "EXPIRED"}
                              or (row.state == "READY" and row.intent_id != "pendinghash")):
            return self._json(409, {"error": "intent_mismatch"})
        requested_intent = body.get("intentId")
        if requested_intent and row.intent_id not in {requested_intent, "pendinghash"} and row.intent_id != requested_intent:
            return self._json(409, {"error": "intent_mismatch"})
        self.source_cache.note_use(video_id)
        sys.stderr.write(f"revision-prepare-start revision={revision_id}\n")
        sys.stderr.flush()
        spec_key = f"{source_id}:{lib_origin.canonical_spec(ranges).hex()}"
        slot, joined = lib_origin.begin_revision_encode(video_id, spec_key, revision_id)
        lib_origin.bind_encode_slot(slot)
        conn = headers.get("_conn")
        if not joined and conn is not None:
            threading.Thread(
                target=_watch_prepare_connection,
                args=(conn, slot),
                name="revision-prepare-watch",
                daemon=True,
            ).start()
        try:
            if joined:
                if not slot.done.wait(limits.FFMPEG_TIMEOUT_S):
                    _log_failed("revision-prepare", reason="JoinTimeout", video=video_id, rev=revision_id)
                    return self._text(500, b"unavailable")
                if slot.cancelled.is_set():
                    return self._text(499, b"superseded")
                lib_origin.bind_encode_slot(None)
            try:
                origin = self._origin_for(
                    video_id, source_id, ranges, revision_id=revision_id if _namespace(self.cache, revision_id) else None,
                )
                _write_namespace(self.cache, revision_id, origin.rev)
                self._persist_ranges(revision_id, ranges)
                init = origin.ensure_init()
                seg0 = origin.ensure(0)
                if slot.cancelled.is_set():
                    raise lib_origin.EncodeCancelled(slot.reason or "cancelled")
                decoded = _decode_check(init, seg0)
                duration = lib_origin.duration_ticks(origin.segments) / origin.profile.timescale
                captions, chapters = self._write_side_artifacts(revision_id, origin, body, duration)
            except SourceRestoreUnavailable:
                raise
            except lib_origin.EncodeCancelled:
                return self._text(499, b"superseded")
            except lib_origin.MezzanineRequired:
                return self._text(409, b'{"error":"mezzanine_required"}\n', "application/json")
            except Exception as exc:
                _log_failed("revision-prepare", exc, video=video_id, rev=revision_id)
                return self._text(500, b"unavailable")
            if slot.cancelled.is_set():
                return self._text(499, b"superseded")
            if decoded < 1 or b"#EXT-X-ENDLIST" not in origin.playlist:
                _log_failed(
                    "revision-prepare",
                    reason="Undecoded",
                    video=video_id,
                    rev=revision_id,
                    decoded=decoded,
                )
                return self._text(500, b"unavailable")
            sys.stderr.write(f"revision-prepare-complete revision={revision_id}\n")
            sys.stderr.flush()
            intent_id = str(requested_intent) if requested_intent else origin.rev
            snaps = lib_origin.range_snaps(origin.ticks, origin.durs, ranges, origin.profile.timescale)
            return self._attested({
            "attestationVersion": lib_origin.ATTESTATION_VERSION,
            "captionsSha256": hashlib.sha256(captions).hexdigest(),
            "chaptersSha256": hashlib.sha256(chapters).hexdigest(),
            "decoded": True,
            "decodedFrames": decoded,
            "durationSeconds": duration,
            "durationTicks": lib_origin.duration_ticks(origin.segments),
            "encoderHash": origin.encoder_hash,
            "maxHoldTicks": lib_origin.max_hold_ticks(origin.durs),
            "rangeSnaps": snaps,
            "sourceEndTicks": lib_origin.source_end_ticks(origin.ticks, origin.durs),
            "timescale": origin.profile.timescale,
            "initSha256": hashlib.sha256(init).hexdigest(),
            "intentId": intent_id,
            "playlistDurationSeconds": duration,
            "playlistHasEndList": True,
            "playlistSha256": hashlib.sha256(origin.playlist).hexdigest(),
            "ready": True,
            "seg0DecodedFrames": decoded,
            "seg0Sha256": hashlib.sha256(seg0).hexdigest(),
            "segmentCount": len(origin.segments),
            "segmentPlanVersion": origin.segment_plan_version,
            "thumbnailSha256": "pending",
        })
        finally:
            lib_origin.bind_encode_slot(None)
            if not joined:
                slot.finish()

    def _download_current(self, video_id: str, revision_id: str) -> bool:
        row = self.store.recheck(video_id, revision_id)
        return bool(row and row["revision_state"] == "CURRENT"
                    and row["current_revision_id"] == revision_id
                    and row["current_generation"] is not None
                    and row["current_generation"] == row["revision_generation"])

    def _internal_download(self, revision_id: str) -> tuple[int, bytes | StreamedBody, str, dict[str, str]]:
        row = self.store.revision(revision_id)
        if row is None:
            return self._text(404, b"not found")
        if not self._download_current(row.video_id, revision_id):
            return self._text(409, b"superseded")
        body = None
        transferred = False
        try:
            body = self._open_download_media({"revision": row})
            if body is None:
                return self._text(404, b"not found")
            namespace = body.path.relative_to(self.cache / "ns").parts[:-1]
            if (len(namespace) != 4 or not all(_sha64(part) for part in namespace)
                    or namespace[2] != _namespace(self.cache, revision_id)):
                return self._text(500, b"unavailable")
            if not self._download_current(row.video_id, revision_id):
                return self._text(409, b"superseded")
            extra = {
                "Cache-Control": NO_STORE,
                "X-Cap-Video-Id": row.video_id,
                "X-Cap-Revision-Id": revision_id,
                "X-Cap-Source-Id": row.source_id,
                "X-Cap-Generation": str(row.generation),
                "X-Cap-Namespace": "/".join(namespace),
            }
            transferred = True
            return 200, body, "video/mp4", extra
        except SourceRestoreUnavailable:
            raise
        except Exception as exc:
            _log_failed("revision-download", exc, video=row.video_id, rev=revision_id)
            return self._text(500, b"unavailable")
        finally:
            if body is not None and not transferred:
                body.close()

    def _request_download(self, revision_id: str, *, automatic: bool = False) -> tuple[int, bytes, str, dict[str, str]]:
        row = self.store.revision(revision_id)
        if row is None:
            return self._text(404, b"not found")
        if automatic and not self._download_current(row.video_id, revision_id):
            return self._text(409, b"superseded")
        self.source_cache.note_use(row.video_id)
        ranges_path = self.cache / "revisions" / _safe(revision_id) / "ranges.json"
        if not ranges_path.is_file():
            return self._text(404, b"not found")
        hold = lib_origin.begin_download_hold(row.video_id, revision_id)
        try:
            ranges = json.loads(ranges_path.read_text())
            origin = self._origin_for(row.video_id, row.source_id, ranges, revision_id=revision_id) if hold is not None else None
        except SourceRestoreUnavailable:
            raise
        except Exception as exc:
            _log_failed(
                "revision-download",
                exc,
                video=row.video_id,
                rev=revision_id,
                kind="download.mp4",
            )
            return self._text(500, b"unavailable")
        finally:
            if hold is not None:
                hold.finish()
        with self._download_lock:
            # ponytail: first verification still hashes under this lock; upgrade to verification outside the lock.
            ready = origin is not None and _download_ready(origin, verify_hash=False)
            job = self._downloads.get(revision_id)
            if ready and (job is None or job.thread is None or not job.thread.is_alive()):
                self._downloads.pop(revision_id, None)
                return self._json(200, {"status": "ready"})
            if ready:
                return self._json(200, {"status": "ready"})
            if job is not None and job.thread is not None and job.thread.is_alive():
                return self._json(202, {"status": "building"})
            if job is not None and job.failed and not job.reported:
                job.reported = True
                self._downloads.pop(revision_id, None)
                if job.restore_failed:
                    return self._restore_unavailable()
                if job.busy:
                    return self._text(503, b"encode busy")
                return self._text(500, b"unavailable")
            job = DownloadJob()
            thread = threading.Thread(
                target=self._run_download,
                args=(revision_id, row.video_id, row.source_id, ranges, job, automatic),
                name="revision-download",
                daemon=True,
            )
            job.thread = thread
            self._downloads[revision_id] = job
            thread.start()
            return self._json(202, {"status": "building"})

    def _run_download(
        self,
        revision_id: str,
        video_id: str,
        source_id: str,
        ranges: list[dict],
        job: DownloadJob,
        automatic: bool = False,
    ) -> None:
        try:
            _lower_child_priority()
            gate = self.download_gate
            if gate is not None:
                gate()
            with self._download_lock:
                self.download_builds += 1
            while True:
                slot = None
                origin = None
                deadline = time.monotonic() + limits.FFMPEG_TIMEOUT_S
                while slot is None:
                    if automatic and not self._download_current(video_id, revision_id):
                        return
                    if time.monotonic() > deadline:
                        raise TimeoutError("encode busy")
                    slot = lib_origin.begin_download_hold(video_id, revision_id)
                    if slot is None:
                        time.sleep(0.05)
                lib_origin.bind_encode_slot(slot)
                try:
                    origin = self._origin_for(video_id, source_id, ranges, revision_id=revision_id)
                    if automatic:
                        remux_download(origin, slot, lambda: self._download_current(video_id, revision_id))
                    else:
                        remux_download(origin, slot)
                    slot.finish()
                    return
                except lib_origin.EncodeCancelled:
                    # A newer revision owns the existing encode slot. Obsolete
                    # exports may be requested again; do not keep retrying them.
                    if slot.reason == "superseded":
                        return
                    continue
                except DownloadYield:
                    slot.finish()
                    if origin is None:
                        continue
                    deadline = time.monotonic() + 30
                    while origin.playback_waiting():
                        if time.monotonic() > deadline:
                            break
                        time.sleep(0.01)
                    continue
                finally:
                    lib_origin.bind_encode_slot(None)
                    if not slot.finished:
                        slot.finish()
        except Exception as exc:
            job.failed = True
            job.restore_failed = isinstance(exc, SourceRestoreUnavailable)
            # Reported as 503 so the web job keeps its backoff but does not
            # spend a terminal failed cycle on a busy origin.
            job.busy = isinstance(exc, TimeoutError) and str(exc) == "encode busy"
            _log_failed(
                "revision-download",
                exc,
                video=video_id,
                rev=revision_id,
                kind="download.mp4",
            )

    def _serve_download(
        self,
        snap: dict,
        video_id: str,
        revision_id: str,
        headers,
    ) -> tuple[int, bytes | StreamedBody, str, dict[str, str]]:
        body = None
        transferred = False
        try:
            body = self._open_download_media(snap)
            if body is None:
                return self._json(202, {"status": "unavailable"})
            if self.before_send is not None:
                self.before_send(snap)
            again = self._recheck(video_id, revision_id)
            if again is None or (
                again["current_revision_id"] != snap["current_revision_id"]
                or again["current_generation"] != snap["generation"]
                or int(again["publication_epoch"]) != snap["publication_epoch"]
                or int(again["policy_epoch"]) != snap["policy_epoch"]
                or again["revision_state"] not in {"CURRENT", "READY"}
                or int(again["revision_generation"]) != snap["generation"]
            ):
                return self._text(410, b"gone")
            extra = {
                "Accept-Ranges": "bytes",
                "Cache-Control": NO_STORE,
                "Referrer-Policy": REFERRER,
            }
            size = body.length
            range_header = next(
                (value for key, value in headers.items() if key.lower() == "range"),
                None,
            )
            status = 200
            if range_header:
                parsed_range = parse_byte_range(range_header, size)
                if parsed_range is None:
                    return self._text(416, b"range")
                start, end = parsed_range
                extra["Content-Range"] = f"bytes {start}-{end}/{size}"
                body.start = start
                body.length = end - start + 1
                status = 206
            transferred = True
            return status, body, "video/mp4", extra
        except SourceRestoreUnavailable:
            raise
        except Exception as exc:
            _log_failed("media", exc, video=video_id, rev=revision_id, kind="download.mp4")
            return self._text(500, b"unavailable")
        finally:
            if body is not None and not transferred:
                body.close()

    def _open_download_media(self, snap: dict) -> StreamedBody | None:
        rev = snap["revision"]
        ranges_path = self.cache / "revisions" / rev.revision_id / "ranges.json"
        if not ranges_path.is_file():
            return None
        ranges = json.loads(ranges_path.read_text())
        origin = self._origin_for(
            rev.video_id,
            rev.source_id,
            ranges,
            expected_sha=snap.get("source_sha256"),
            source_key=snap.get("source_live_key"),
            revision_id=rev.revision_id,
        )
        if origin.rev != _namespace(self.cache, rev.revision_id):
            raise lib_origin.CacheIntegrityError("intent mismatch")
        return _open_download(origin)

    def drain_downloads(self, timeout: float = 30) -> None:
        with self._download_lock:
            threads = [job.thread for job in self._downloads.values() if job.thread is not None]
        for thread in threads:
            thread.join(timeout)

    def _media(self, method: str, match: re.Match, query: dict, headers) -> tuple[int, bytes | StreamedBody, str, dict[str, str]]:
        video_id = match.group("video")
        revision_id = match.group("rev")
        token = (query.get("t") or [""])[0]
        try:
            parsed = grant_mod.verify(self.grant_keys, token, now=int(self.now()))
        except grant_mod.GrantError:
            return self._text(401, b"unauthorized")
        if parsed.video_id != video_id or parsed.revision_id != revision_id:
            return self._text(403, b"forbidden")
        started = time.perf_counter()
        snap = self._authorize(video_id, revision_id, parsed)
        authorized = time.perf_counter()
        if isinstance(snap, tuple):
            return snap
        kind = match.group("kind")
        if parsed.artifact == "download" and kind != "download.mp4":
            return self._text(403, b"forbidden")
        if kind == "download.mp4" and parsed.artifact != "download":
            return self._text(403, b"forbidden")
        if kind == "download.mp4":
            return self._serve_download(snap, video_id, revision_id, headers)
        range_header = headers.get("Range")
        prefetched = None
        try:
            if range_header and kind.startswith("seg/"):
                prefetched = self._range_segment(snap, int(match.group("n")), range_header, "video/mp4")
            if prefetched is None:
                body, content_type = self._artifact(snap, kind, match, token)
            else:
                body, content_type = prefetched[1], prefetched[2]
        except SideArtifactMissing:
            return self._text(404, b"not found")
        except SideArtifactRejected as exc:
            _log_failed("media", exc, video=video_id, rev=revision_id, kind=kind)
            return self._text(500, b"unavailable")
        except IndexError:
            return self._text(404, b"not found")
        except TimeoutError:
            status, body, content_type, extra = self._text(503, b"encode busy")
            extra["Retry-After"] = limits.RETRY_AFTER_S
            return status, body, content_type, extra
        except SourceRestoreUnavailable:
            raise
        except (lib_origin.MezzanineRequired, lib_origin.CacheIntegrityError, Exception) as exc:
            _log_failed("media", exc, video=video_id, rev=revision_id, kind=kind)
            return self._text(500, b"unavailable")
        artifact_ready = time.perf_counter()
        if self.before_send is not None:
            self.before_send(snap)
        again = self._recheck(video_id, revision_id)
        if os.environ.get("CAP_WORKER_TIMING") == "1":
            print("origin-media-timing " + json.dumps({"videoId": video_id, "revisionId": revision_id, "kind": kind, "authorizeMs": round((authorized - started) * 1000, 3), "artifactMs": round((artifact_ready - authorized) * 1000, 3), "recheckMs": round((time.perf_counter() - artifact_ready) * 1000, 3)}), flush=True)
        if again is None:
            return self._text(410, b"gone")
        if (
            again["current_revision_id"] != snap["current_revision_id"]
            or again["current_generation"] != snap["generation"]
            or int(again["publication_epoch"]) != snap["publication_epoch"]
            or int(again["policy_epoch"]) != snap["policy_epoch"]
            or again["revision_state"] not in {"CURRENT", "READY"}
            or int(again["revision_generation"]) != snap["generation"]
        ):
            return self._text(410, b"gone")
        if prefetched is not None:
            return prefetched
        extra = {
            "Accept-Ranges": "bytes",
            "Cache-Control": NO_STORE,
            "Referrer-Policy": REFERRER,
        }
        if kind == "thumbnail.jpg":
            extra["X-Cap-Thumbnail"] = "ready"
        if range_header:
            status, chunk, content_range = _slice(body, range_header)
            if status != 206:
                return self._text(status, chunk)
            extra["Content-Range"] = content_range
            return status, chunk, content_type, extra
        return 200, body, content_type, extra

    def _recheck(self, video_id: str, revision_id: str) -> dict | None:
        return self.store.recheck(video_id, revision_id)

    def _authorize(self, video_id: str, revision_id: str, parsed) -> dict | tuple:
        snap = self.store.authorize(video_id, revision_id)
        if snap is None:
            return self._text(410, b"gone")
        video = snap.video
        pub = snap.publication
        rev = snap.revision
        if pub is None or rev is None or rev.video_id != video_id:
            return self._text(410, b"gone")
        if pub.current_revision_id != revision_id or rev.state not in {"CURRENT", "READY"}:
            return self._text(410, b"gone")
        if int(pub.publication_epoch) != parsed.publication_epoch or int(pub.policy_epoch) != parsed.policy_epoch:
            return self._text(410, b"gone")
        if pub.current_generation is None or int(rev.generation) != int(pub.current_generation):
            return self._text(410, b"gone")
        if video.bucket not in {None, "", "cap"}:
            return self._text(403, b"forbidden")
        return {
            "allocated_generation": int(pub.generation),
            "current_revision_id": pub.current_revision_id,
            "generation": int(pub.current_generation),
            "policy_epoch": int(pub.policy_epoch),
            "publication_epoch": int(pub.publication_epoch),
            "revision": rev,
            "source_live_key": snap.source_live_key,
            "source_sha256": snap.source_sha256,
            "video_id": video_id,
        }

    def _artifact(self, snap: dict, kind: str, match: re.Match, token: str) -> tuple[bytes, str]:
        rev = snap["revision"]
        durable = self._durable_artifact(snap, kind)
        if durable is not None:
            body, content_type, _namespace_id = durable
            if kind == "playlist.m3u8":
                body = lib_origin.playlist_with_grant(body.decode(), token)
            return body, content_type
        ranges = json.loads((self.cache / "revisions" / rev.revision_id / "ranges.json").read_text())
        origin = self._origin_for(
            rev.video_id,
            rev.source_id,
            ranges,
            expected_sha=snap.get("source_sha256"),
            source_key=snap.get("source_live_key"),
            revision_id=rev.revision_id,
        )
        if origin.rev != _namespace(self.cache, rev.revision_id):
            raise lib_origin.CacheIntegrityError("intent mismatch")
        if kind == "playlist.m3u8":
            return lib_origin.playlist_with_grant(origin.playlist.decode(), token), "application/vnd.apple.mpegurl"
        if kind == "init.mp4":
            return origin.ensure_init(), "video/mp4"
        if kind.startswith("seg/"):
            return origin.ensure(int(match.group("n"))), "video/mp4"
        if kind == "captions.vtt":
            return read_verified_side(self.service_secret, self.cache, rev.revision_id, "captions.vtt"), "text/vtt"
        if kind == "chapters.json":
            return read_verified_side(self.service_secret, self.cache, rev.revision_id, "chapters.json"), "application/json"
        if kind == "thumbnail.jpg":
            return read_verified_side(self.service_secret, self.cache, rev.revision_id, "thumbnail.jpg"), "image/jpeg"
        if kind == "download.mp4":
            body = _open_download(origin)
            if body is None:
                raise FileNotFoundError("revision mp4 is not required before finish")
            return b"".join(body), "video/mp4"
        raise FileNotFoundError(kind)

    def _durable_artifact(self, snap: dict, kind: str) -> tuple[bytes, str, str] | None:
        endpoint = os.environ.get("ORIGIN_OBJECT_URL_ENDPOINT", "").rstrip("/")
        if not endpoint:
            return None
        rev = snap["revision"]
        path = "/api/internal/origin/revision-artifact?" + urlencode({
            "videoId": rev.video_id, "revisionId": rev.revision_id, "name": kind,
        })
        token = service_auth.sign_request(self.service_secret, "GET", path, audience="web-revision-artifact")
        task = {"url": endpoint + path, "token": token}
        script = """
import json, sys, urllib.request
class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None
task = json.load(sys.stdin)
http = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
request = urllib.request.Request(task["url"], headers={"x-cap-origin-service": task["token"]})
with http.open(request, timeout=15) as response:
    if response.status not in (200, 204):
        raise ValueError("artifact unavailable")
    size = int(response.headers.get("Content-Length", "0"))
    if size < 0 or size > 32 * 1024 * 1024:
        raise ValueError("artifact too large")
    data = response.read(size + 1)
    if len(data) != size:
        raise ValueError("artifact length mismatch")
    print(json.dumps({"status": response.status, "headers": dict(response.headers)}), flush=True)
    sys.stdout.buffer.write(data)
"""
        try:
            result = subprocess.run([sys.executable, "-c", script], input=json.dumps(task).encode(),
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=40, check=True)
            encoded, body = result.stdout.split(b"\n", 1)
            response = json.loads(encoded)
            if response["status"] == 204:
                return None
            headers = {key.lower(): value for key, value in response["headers"].items()}
            namespace = headers.get("x-cap-namespace", "")
            expected = {
                "x-cap-video-id": rev.video_id, "x-cap-revision-id": rev.revision_id,
                "x-cap-source-id": rev.source_id, "x-cap-generation": str(rev.generation),
                "x-cap-publication-epoch": str(snap["publication_epoch"]),
                "x-cap-policy-epoch": str(snap["policy_epoch"]),
            }
            if (any(headers.get(key) != value for key, value in expected.items())
                    or re.fullmatch(r"[a-f0-9]{64}(?:/[a-f0-9]{64}){3}", namespace) is None
                    or (_namespace(self.cache, rev.revision_id) and _namespace(self.cache, rev.revision_id) != namespace.split("/")[2])
                    or hashlib.sha256(body).hexdigest() != headers.get("x-cap-sha256")
                    or len(body) != int(headers.get("content-length", "0"))
                    or (kind in SIDE_CONTENT_TYPES and len(body) > SIDE_MAX_BYTES)):
                raise StorageError("durable artifact identity mismatch")
            content_type = SIDE_CONTENT_TYPES.get(kind, "application/vnd.apple.mpegurl" if kind == "playlist.m3u8" else "video/mp4")
            return body, content_type, namespace
        except Exception:
            raise StorageError("durable artifact unavailable") from None

    def _origin_for(
        self,
        video_id: str,
        source_id: str,
        ranges: list[dict],
        expected_sha: str | None = None,
        source_key: str | None = None,
        revision_id: str | None = None,
    ) -> lib_origin.Origin:
        cache_id = self._cache_id(video_id, source_id)
        with self.source_cache.use(video_id, cache_id, key=source_key, sha=expected_sha):
            # ponytail: capb2 cold max 456ms, warm median 0.11ms; keep authorization, profile identity before optimizing.
            started = time.perf_counter()
            mezz, original, source_sha = self._source_files(video_id, source_id, expected_sha, source_key, cache_id=cache_id)
            source_ready = time.perf_counter()
            if os.environ.get("CAP_WORKER_TIMING") == "1":
                print("origin-source-timing " + json.dumps({"videoId": video_id, "ms": round((source_ready - started) * 1000, 3)}), flush=True)
            expected_rev = _namespace(self.cache, revision_id) if revision_id is not None else None
            base_key = f"{mezz.parent}:{source_sha}:{lib_origin.canonical_spec(ranges).hex()}"
            keys = (f"{base_key}:{expected_rev}", f"{base_key}:new") if expected_rev is not None else (f"{base_key}:new",)
            with self._lock:
                for key in keys:
                    found = self._origins.get(key)
                    if found is not None and (expected_rev is None or found[0].rev == expected_rev):
                        origin, _seen = found
                        self._origins[key] = (origin, time.monotonic())
                        break
                else:
                    origin = None
            if origin is not None:
                self.source_cache.use_namespace(origin.mezz_sha256)
                return origin
            audio = lib_audio.audio_source_for(original, mezz)
            origin = lib_origin.Origin(mezz, audio, self.cache, ranges, source_sha, expected_rev=expected_rev)
            self.source_cache.use_namespace(origin.mezz_sha256)
            now = time.monotonic()
            with self._lock:
                self._evict_origins(now)
                for key in keys:
                    found = self._origins.get(key)
                    if found is not None and (expected_rev is None or found[0].rev == expected_rev):
                        origin, _seen = found
                        self._origins[key] = (origin, now)
                        return origin
                key = f"{base_key}:{expected_rev or 'new'}"
                self._origins[key] = (origin, now)
                self.source_cache.holders[id(origin)] = origin
                self._evict_origins(now)
                return origin

    def _evict_origins(self, now: float) -> None:
        stale = [key for key, (_origin, seen) in self._origins.items() if now - seen > limits.ORIGIN_CACHE_TTL_S]
        for key in stale:
            self._origins.pop(key, None)
        while len(self._origins) > limits.ORIGIN_CACHE_MAX:
            oldest = min(self._origins, key=lambda item: self._origins[item][1])
            self._origins.pop(oldest, None)

    def _identity(self, key: str) -> ObjectIdentity | None:
        now = time.monotonic()
        with self._lock:
            remembered = self._sha_ident.get(key)
            if remembered is not None and now - remembered[1] < limits.SHA_IDENT_TTL_S:
                return remembered[0]
        try:
            ident = self.objects.head(key)
        except StorageError:
            return None
        with self._lock:
            self._sha_ident[key] = (ident, now)
            while len(self._sha_ident) > limits.SHA_CACHE_MAX:
                self._sha_ident.pop(next(iter(self._sha_ident)))
        return ident

    def _source_files(
        self,
        video_id: str,
        source_id: str,
        expected_sha: str | None = None,
        source_key: str | None = None,
        *,
        cache_id: str | None = None,
    ) -> tuple[Path, Path, str]:
        root = self.source_cache.root(cache_id or self._cache_id(video_id, source_id))
        original = root / "original.mp4"
        mezz = root / "mezz.mp4"
        if not mezz.is_file() or not original.is_file():
            raise lib_origin.MezzanineRequired("mezzanine missing")
        bind = load_source_bind(mezz)
        bound = bind.get("source_sha256")
        key = source_key or self._remembered_key(video_id)
        if (root / RESTORED).is_file():
            restored = json.loads((root / RESTORED).read_text())
            if restored != {"liveKey": key, "sha256": bound} or (expected_sha is not None and expected_sha != bound):
                raise SourceRestoreUnavailable("restored source identity changed")
            return mezz, original, bound
        ident = self._identity(key) if key and os.environ.get("ORIGIN_SHA_REHASH") != "1" else None
        cached = self._sha_cache.get(ident) if ident is not None else None
        if cached is None:
            cached = lib_origin.sha256_file(original)
            self.sha_hashes += 1
            if ident is not None:
                self._sha_cache.put(ident, cached)
        else:
            self.sha_hits += 1
        if bound != cached:
            raise lib_origin.CacheIntegrityError("source sha mismatch")
        if expected_sha is not None and expected_sha != cached:
            raise lib_origin.CacheIntegrityError("source projection mismatch")
        return mezz, original, cached

    def _remembered_key(self, video_id: str) -> str | None:
        mapped = self.cache / "by-video" / f"{_safe(video_id)}.json"
        if not mapped.is_file():
            return None
        return str(json.loads(mapped.read_text()).get("sourceKey") or "") or None

    def _range_segment(self, snap: dict, index: int, header: str, content_type: str) -> tuple | None:
        if os.environ.get("ORIGIN_OBJECT_URL_ENDPOINT"):
            return None
        rev = snap["revision"]
        ranges = json.loads((self.cache / "revisions" / rev.revision_id / "ranges.json").read_text())
        origin = self._origin_for(
            rev.video_id,
            rev.source_id,
            ranges,
            expected_sha=snap.get("source_sha256"),
            source_key=snap.get("source_live_key"),
            revision_id=rev.revision_id,
        )
        path = origin.segment_path(index)
        marker = str(path)
        now = time.monotonic()
        if marker not in self._validated or not path.is_file():
            origin.ensure(index)
            self._validated[marker] = now
            while len(self._validated) > limits.ORIGIN_CACHE_MAX:
                self._validated.pop(next(iter(self._validated)))
            return None
        status, chunk, content_range = read_file_range(path, header)
        if status != 206:
            return self._text(status, chunk)
        return status, chunk, content_type, {
            "Accept-Ranges": "bytes",
            "Cache-Control": NO_STORE,
            "Content-Range": content_range,
            "Referrer-Policy": REFERRER,
        }

    def _materialize_original(self, source_id: str, key: str, *, identity: ObjectIdentity | None = None) -> Path:
        root = self.cache / "sources" / _safe(source_id)
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        dest = root / "original.mp4"
        if self._local_bind_matches(dest, key):
            return dest
        had_local = dest.is_file()
        self.objects.get_to(key, dest)
        if had_local:
            self.download_builds += 1
        private(dest)
        try:
            head = identity if identity is not None else self.objects.head(key)
        except Exception:
            dest.unlink(missing_ok=True)
            raise
        atomic_write(
            dest.with_name("original.fingerprint.json"),
            json.dumps(
                {"etag": head.etag, "version": head.version, "size": head.size}
            ).encode(),
            sync=False,
        )
        return dest

    def _write_captions(self, revision_id: str, headers) -> tuple[int, bytes, str, dict[str, str]]:
        try:
            body = json.loads(headers.get("_body") or b"{}")
            vtt = body.get("captionsVtt")
            if not isinstance(vtt, str) or "-->" not in vtt:
                return self._text(400, b"bad request")
        except (json.JSONDecodeError, TypeError):
            return self._text(400, b"bad request")
        video_id = body.get("videoId")
        if not isinstance(video_id, str) or body.get("revisionId") != revision_id:
            return self._text(400, b"bad request")
        if any(type(body.get(field)) is not int for field in ("generation", "publicationEpoch", "policyEpoch")):
            return self._text(400, b"bad request")
        self.source_cache.note_use(video_id)

        def matches_current():
            snapshot = self.store.authorize(video_id, revision_id)
            if snapshot is None or snapshot.publication is None or snapshot.revision is None:
                return False
            pub, rev = snapshot.publication, snapshot.revision
            return (
                rev.video_id == video_id and rev.revision_id == revision_id and rev.state == "CURRENT"
                and pub.current_revision_id == revision_id and pub.current_generation == rev.generation
                and rev.generation == body["generation"] and rev.intent_id == body.get("intentId")
                and rev.source_id == body.get("sourceId") and pub.publication_epoch == body["publicationEpoch"]
                and pub.policy_epoch == body["policyEpoch"] and snapshot.source_sha256 == body.get("sourceSha256")
                and isinstance(snapshot.source_sha256, str) and len(snapshot.source_sha256) == 64
            )

        with _side_file_lock(self.cache, revision_id):
            if not matches_current():
                return self._text(409, b"caption target changed")
            encoded = vtt.encode()
            digest = write_signed_side(self.service_secret, self.cache, revision_id, "captions.vtt", encoded)
            verified = read_verified_side(self.service_secret, self.cache, revision_id, "captions.vtt")
            if hashlib.sha256(verified).hexdigest() != digest or b"-->" not in verified:
                return self._text(500, b"caption readback failed")
            if not matches_current():
                return self._text(409, b"caption target changed")
        return self._json(200, {"sha256": digest, "name": "captions.vtt"})

    def _local_bind_matches(self, dest: Path, key: str) -> bool:
        mezz = dest.with_name("mezz.mp4")
        if not dest.is_file() or not mezz.with_suffix(".source-bind.json").is_file():
            return False
        try:
            head = self.objects.head(key)
            bind = load_source_bind(mezz)
        except Exception:
            return False
        if head.size != dest.stat().st_size:
            return False
        recorded = dest.with_name("original.fingerprint.json")
        remote = {"etag": head.etag, "version": head.version, "size": head.size}
        if not head.etag and not head.version:
            return False
        if recorded.is_file():
            previous = json.loads(recorded.read_text())
            if (
                previous.get("etag") != remote["etag"]
                or previous.get("version") != remote["version"]
                or previous.get("size") != remote["size"]
            ):
                return False
        else:
            return False
        return bind.get("source_sha256") == lib_origin.sha256_file(dest)

    def _persist_ranges(self, revision_id: str, ranges: list[dict]) -> None:
        path = self.cache / "revisions" / _safe(revision_id) / "ranges.json"
        atomic_write(path, json.dumps(ranges).encode(), sync=False)

    def _write_side_artifacts(self, revision_id: str, origin: lib_origin.Origin, body: dict, duration: float) -> tuple[bytes, bytes]:
        if isinstance(body.get("captionsVtt"), str):
            vtt = body["captionsVtt"].encode()
        else:
            captions = lib_origin.remap_cues(list(body.get("captions") or []), origin.ranges, text_key="text")
            vtt = _vtt(captions)
        if isinstance(body.get("chaptersJson"), str):
            chapters_doc = body["chaptersJson"].encode()
        else:
            chapters = lib_origin.remap_cues(list(body.get("chapters") or []), origin.ranges, text_key="title")
            chapters_doc = (json.dumps({"chapters": chapters}, sort_keys=True) + "\n").encode()
        write_signed_side(self.service_secret, self.cache, revision_id, "captions.vtt", vtt)
        write_signed_side(self.service_secret, self.cache, revision_id, "chapters.json", chapters_doc)
        note_duration = body.get("durationSeconds")
        bound = float(note_duration) if isinstance(note_duration, (int, float)) else duration
        schedule_thumbnail(
            origin,
            bound,
            cache=self.cache,
            secret=self.service_secret,
            revision_id=revision_id,
        )
        return vtt, chapters_doc

    def _remember_source(self, video_id: str, cache_id: str, source_key: str) -> None:
        path = self.cache / "by-video" / f"{_safe(video_id)}.json"
        atomic_write(
            path,
            json.dumps({"cacheId": cache_id, "sourceKey": source_key}).encode(),
            sync=False,
        )

    def _cache_id(self, video_id: str, source_id: str) -> str:
        mapped = self.cache / "by-video" / f"{_safe(video_id)}.json"
        if mapped.is_file():
            return str(json.loads(mapped.read_text())["cacheId"])
        return cache_source_id(source_id)

    def _internal_artifact(self, match: re.Match) -> tuple[int, bytes, str, dict[str, str]]:
        revision_id = match.group("rev")
        kind = match.group("name")
        ranges_path = self.cache / "revisions" / revision_id / "ranges.json"
        row = self.store.revision(revision_id)
        if row is None:
            return self._text(404, b"not found")
        if not ranges_path.is_file():
            pub = self.store.publication(row.video_id)
            if pub is None or pub.current_revision_id != revision_id or pub.current_generation != row.generation or row.state != "CURRENT":
                return self._text(404, b"not found")
            self.source_cache.note_use(row.video_id)
            try:
                durable = self._durable_artifact({"revision": row, "publication_epoch": pub.publication_epoch, "policy_epoch": pub.policy_epoch}, kind)
                again = self._recheck(row.video_id, revision_id)
                if durable is not None and again is not None and (
                        again["current_revision_id"] == revision_id and again["current_generation"] == row.generation
                        and again["publication_epoch"] == pub.publication_epoch and again["policy_epoch"] == pub.policy_epoch
                        and again["revision_state"] == "CURRENT"):
                    return 200, durable[0], durable[1], {
                        "Cache-Control": NO_STORE, "Accept-Ranges": "bytes",
                        "Content-Length": str(len(durable[0])), "X-Cap-Namespace": durable[2],
                        "X-Cap-Video-Id": row.video_id, "X-Cap-Revision-Id": row.revision_id,
                        "X-Cap-Source-Id": row.source_id, "X-Cap-Generation": str(row.generation),
                        **({"X-Cap-Thumbnail": "ready"} if kind == "thumbnail.jpg" else {}),
                    }
                return self._text(404, b"not found")
            except Exception:
                return self._text(500, b"unavailable")
        try:
            ranges = json.loads(ranges_path.read_text())
            origin = self._origin_for(row.video_id, row.source_id, ranges, revision_id=revision_id)
            if origin.rev != _namespace(self.cache, revision_id):
                _log_failed(
                    "artifact",
                    reason="NamespaceMismatch",
                    video=row.video_id,
                    rev=revision_id,
                    kind=kind,
                )
                return self._text(500, b"unavailable")
            if kind == "playlist.m3u8":
                body, content_type = origin.playlist, "application/vnd.apple.mpegurl"
            elif kind == "init.mp4":
                body, content_type = origin.ensure_init(), "video/mp4"
            elif kind.startswith("seg/"):
                body, content_type = origin.ensure(int(match.group("n"))), "video/mp4"
            elif kind == "captions.vtt":
                body, content_type = read_verified_side(self.service_secret, self.cache, revision_id, "captions.vtt"), "text/vtt"
            elif kind == "chapters.json":
                body, content_type = read_verified_side(self.service_secret, self.cache, revision_id, "chapters.json"), "application/json"
            elif kind == "thumbnail.jpg":
                body = read_verified_side(self.service_secret, self.cache, revision_id, "thumbnail.jpg")
                content_type = "image/jpeg"
            else:
                return self._text(404, b"not found")
        except TimeoutError:
            status, body, content_type, extra = self._text(503, b"encode busy")
            extra["Retry-After"] = limits.RETRY_AFTER_S
            return status, body, content_type, extra
        except SourceRestoreUnavailable:
            raise
        except Exception as exc:
            _log_failed("artifact", exc, video=row.video_id, rev=revision_id, kind=kind)
            return self._text(500, b"unavailable")
        return 200, body, content_type, {
            "Cache-Control": NO_STORE, "Accept-Ranges": "bytes",
            "Content-Length": str(len(body)),
            "X-Cap-Video-Id": row.video_id, "X-Cap-Revision-Id": row.revision_id,
            "X-Cap-Source-Id": row.source_id, "X-Cap-Generation": str(row.generation),
            "X-Cap-Namespace": origin.namespace,
            **({"X-Cap-Thumbnail": "ready"} if kind == "thumbnail.jpg" else {}),
        }

    def _text(self, status: int, body: bytes, content_type: str = "text/plain") -> tuple[int, bytes, str, dict[str, str]]:
        return status, body, content_type, {"Cache-Control": NO_STORE, "Referrer-Policy": REFERRER}

    def _attested(self, payload: dict) -> tuple[int, bytes, str, dict[str, str]]:
        body = service_auth.canonical_json(payload)
        return 200, body, "application/json", {
            "Cache-Control": NO_STORE,
            "Referrer-Policy": REFERRER,
            service_auth.ATTESTATION_HEADER: service_auth.sign_attestation(self.service_secret, body),
        }

    def _json(self, status: int, payload: dict) -> tuple[int, bytes, str, dict[str, str]]:
        return status, (json.dumps(payload, sort_keys=True) + "\n").encode(), "application/json", {
            "Cache-Control": NO_STORE,
            "Referrer-Policy": REFERRER,
        }

    def note_timing(self, row: dict) -> None:
        now = time.monotonic()
        self.timings.append((now, row))
        cutoff = now - limits.ORIGIN_CACHE_TTL_S
        if len(self.timings) > limits.TIMINGS_MAX:
            self.timings = [item for item in self.timings if item[0] >= cutoff][-limits.TIMINGS_MAX:]

    def _remember_sha(self, key: str, sha256: str, *, identity: ObjectIdentity | None = None) -> None:
        try:
            ident = identity if identity is not None else self.objects.head(key)
        except StorageError:
            return
        self._sha_cache.put(ident, sha256)
        with self._lock:
            self._sha_ident[key] = (ident, time.monotonic())
            while len(self._sha_ident) > limits.SHA_CACHE_MAX:
                self._sha_ident.pop(next(iter(self._sha_ident)))


def cache_source_id(source_id: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9_-]{8,128}", source_id):
        return source_id
    return hashlib.sha256(source_id.encode()).hexdigest()[:32]


def _sha64(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) is not None


def _bounded_keep_ranges(ranges: object) -> list[dict] | None:
    if not isinstance(ranges, list) or not ranges or len(ranges) > limits.MAX_KEEP_RANGES:
        return None
    parsed: list[dict] = []
    previous_end: float | None = None
    for item in ranges:
        if not isinstance(item, dict):
            return None
        start = item.get("start")
        end = item.get("end")
        if isinstance(start, bool) or isinstance(end, bool):
            return None
        if not isinstance(start, (int, float)) or not isinstance(end, (int, float)):
            return None
        start_f = float(start)
        end_f = float(end)
        if (
            not math.isfinite(start_f)
            or not math.isfinite(end_f)
            or start_f < 0
            or end_f <= start_f
            or end_f > limits.MAX_DURATION_S
        ):
            return None
        if previous_end is not None and start_f < previous_end:
            return None
        parsed.append({"start": start_f, "end": end_f})
        previous_end = end_f
    return parsed


def _namespace_path(cache: Path, revision_id: str) -> Path:
    return cache / "revisions" / revision_id / "namespace.txt"


def _write_namespace(cache: Path, revision_id: str, namespace: str) -> None:
    path = _namespace_path(cache, revision_id)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent) as staged:
        staged.write(namespace.encode())
        staged.flush()
        try:
            os.link(staged.name, path)
        except FileExistsError:
            if _namespace(cache, revision_id) != namespace:
                raise lib_origin.CacheIntegrityError("intent mismatch") from None


def _namespace(cache: Path, revision_id: str) -> str:
    path = _namespace_path(cache, revision_id)
    if not path.is_file():
        return ""
    return path.read_text()


def _probe_source(path: Path, bind: dict) -> dict:
    codec = "h264"
    frame_mode = "cfr"
    timebase = f"1/{int(bind['timescale'])}"
    try:
        import av

        container = av.open(str(path))
        try:
            stream = container.streams.video[0]
            codec = stream.codec_context.name or codec
            if stream.time_base:
                timebase = f"{stream.time_base.numerator}/{stream.time_base.denominator}"
            average = getattr(stream, "average_rate", None)
            base = getattr(stream, "base_rate", None)
            if average and base and float(average) != float(base):
                frame_mode = "vfr"
        finally:
            container.close()
    except Exception:
        pass
    return {"codec": codec, "frameMode": frame_mode, "timebase": timebase}


def _bind_jpeg_duration(jpeg: bytes, duration_seconds: float) -> bytes:
    note = f"duration_seconds={duration_seconds:.3f}".encode()
    marker = b"\xff\xfe" + (len(note) + 2).to_bytes(2, "big") + note
    if jpeg[:2] != b"\xff\xd8":
        raise RuntimeError("thumbnail is not jpeg")
    return jpeg[:2] + marker + jpeg[2:]


def hmac_equal(left: bytes, right: bytes) -> bool:
    import hmac
    if len(left) != len(right):
        return False
    return hmac.compare_digest(left, right)


def _safe(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", value):
        raise lib_origin.MezzanineRequired("bad source id")
    return value


def _ranges_from_intent(app: OriginApp, rev) -> list[dict]:
    path = app.cache / "intents" / rev.intent_id / "ranges.json"
    if not path.is_file():
        raise lib_origin.MezzanineRequired("revision spec missing")
    return json.loads(path.read_text())


def remember_ranges(cache: Path, intent_id: str, ranges: list[dict]) -> None:
    path = cache / "intents" / intent_id / "ranges.json"
    atomic_write(path, json.dumps(ranges).encode(), sync=False)


def _read_cache(origin: lib_origin.Origin, name: str) -> bytes:
    path = origin.cache / name
    if not path.is_file():
        raise FileNotFoundError(name)
    return path.read_bytes()


def _vtt(cues: list[dict]) -> bytes:
    lines = ["WEBVTT", ""]
    for index, cue in enumerate(cues, start=1):
        lines.append(str(index))
        lines.append(f"{_ts(float(cue['start']))} --> {_ts(float(cue['end']))}")
        lines.append(str(cue.get("text", "")))
        lines.append("")
    return ("\n".join(lines) + "\n").encode()


def _ts(value: float) -> str:
    ms = int(round(value * 1000))
    hours, rem = divmod(ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    seconds, millis = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}.{millis:03d}"


DOWNLOAD_CHUNK_BYTES = 256 * 1024


class StreamedBody:
    def __init__(self, path: Path, stream: BinaryIO, identity: tuple, chunk_size: int = DOWNLOAD_CHUNK_BYTES) -> None:
        self.path = path
        self.stream = stream
        self.identity = identity
        self.start = 0
        self.length = identity[2]
        self.chunk_size = chunk_size

    def close(self) -> None:
        self.stream.close()

    def __iter__(self):
        remaining = self.length
        stream = self.stream
        try:
            # ponytail: stat identity misses same-stat mutations and concurrent writes; immutable storage if that threat matters.
            if _download_identity(os.fstat(stream.fileno()), self.identity[-1]) != self.identity:
                raise lib_origin.CacheIntegrityError("download changed before read")
            stream.seek(self.start)
            while remaining > 0:
                chunk = stream.read(min(self.chunk_size, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk
        finally:
            self.close()


def parse_byte_range(header: str, size: int) -> tuple[int, int] | None:
    if not header.startswith("bytes=") or "," in header or size <= 0:
        return None
    spec = header.split("=", 1)[1]
    if "-" not in spec:
        return None
    start_s, end_s = spec.split("-", 1)
    if start_s == "":
        return None
    try:
        start = int(start_s)
        end = int(end_s) if end_s else size - 1
    except ValueError:
        return None
    if start < 0 or start >= size or end < start:
        return None
    return start, min(end, size - 1)


def read_file_range(path: Path, header: str) -> tuple[int, bytes, str]:
    size = path.stat().st_size
    if not header.startswith("bytes=") or "," in header:
        return 416, b"range", ""
    start_s, end_s = header.split("=", 1)[1].split("-", 1)
    if start_s == "":
        return 416, b"range", ""
    start = int(start_s)
    end = int(end_s) if end_s else size - 1
    if start < 0 or start >= size or end < start:
        return 416, b"range", ""
    end = min(end, size - 1)
    with path.open("rb") as stream:
        stream.seek(start)
        chunk = stream.read(end - start + 1)
    return 206, chunk, f"bytes {start}-{end}/{size}"


def _slice(body: bytes, header: str) -> tuple[int, bytes, str]:
    if not header.startswith("bytes=") or "," in header:
        return 416, b"range", ""
    start_s, end_s = header.split("=", 1)[1].split("-", 1)
    if start_s == "":
        return 416, b"range", ""
    start = int(start_s)
    end = int(end_s) if end_s else len(body) - 1
    if start < 0 or start >= len(body) or end < start:
        return 416, b"range", ""
    end = min(end, len(body) - 1)
    return 206, body[start:end + 1], f"bytes {start}-{end}/{len(body)}"


def _without_styp(segment: bytes) -> bytes:
    if len(segment) >= 8 and segment[4:8] == b"styp":
        size = int.from_bytes(segment[:4], "big")
        if 8 <= size <= len(segment):
            return segment[size:]
    return segment


def _decode_check(init: bytes, seg0: bytes) -> int:
    import av
    import io
    blob = init + _without_styp(seg0)
    container = av.open(io.BytesIO(blob))
    try:
        stream = container.streams.video[0]
        stream.thread_count = limits.origin_cpus()
        count = 0
        for frame in container.decode(stream):
            if frame.pts is None:
                continue
            count += 1
        return count
    finally:
        container.close()


class SideArtifactMissing(FileNotFoundError):
    pass


class SideArtifactRejected(lib_origin.CacheIntegrityError):
    pass


def _pending_thumbnail() -> bytes:
    return b"\xff\xd8\xff\xd9"


def _jpeg_has_frame(data: bytes) -> bool:
    return (
        len(data) > 4
        and data[:2] == b"\xff\xd8"
        and data[-2:] == b"\xff\xd9"
        and (b"\xff\xc0" in data or b"\xff\xc2" in data)
        and data != _pending_thumbnail()
    )


def _side_dir(cache: Path, revision_id: str) -> Path:
    return cache / "revisions" / _safe(revision_id)


_SIDE_FILE_LOCKS: dict[str, threading.RLock] = {}
_SIDE_FILE_GUARD = threading.Lock()


def _side_file_lock(cache: Path, revision_id: str):
    key = str(_side_dir(cache, revision_id).resolve())
    with _SIDE_FILE_GUARD:
        return _SIDE_FILE_LOCKS.setdefault(key, threading.RLock())


def write_signed_side(secret: bytes, cache: Path, revision_id: str, name: str, data: bytes) -> str:
    with _side_file_lock(cache, revision_id):
        return _write_signed_side(secret, cache, revision_id, name, data)


def _write_signed_side(secret: bytes, cache: Path, revision_id: str, name: str, data: bytes) -> str:
    digest = hashlib.sha256(data).hexdigest()
    body = service_auth.canonical_json({
        "name": name,
        "revisionId": revision_id,
        "sha256": digest,
    })
    mac = service_auth.sign_attestation(secret, body)
    root = _side_dir(cache, revision_id)
    atomic_write(root / name, data, sync=False)
    atomic_write(
        root / f"{name}.attestation.json",
        (json.dumps({"body": body.decode(), "mac": mac}, sort_keys=True) + "\n").encode(),
        sync=False,
    )
    private(root / name)
    return digest


def read_verified_side(secret: bytes, cache: Path, revision_id: str, name: str) -> bytes:
    with _side_file_lock(cache, revision_id):
        return _read_verified_side(secret, cache, revision_id, name)


def _read_verified_side(secret: bytes, cache: Path, revision_id: str, name: str) -> bytes:
    root = _side_dir(cache, revision_id)
    path = root / name
    attestation = root / f"{name}.attestation.json"
    if not path.is_file() or not attestation.is_file():
        raise SideArtifactMissing(name)
    record = json.loads(attestation.read_text())
    body = record.get("body")
    mac = record.get("mac")
    if not isinstance(body, str) or not isinstance(mac, str):
        raise SideArtifactRejected("unsigned side artifact")
    raw = body.encode()
    if not service_auth.verify_attestation(secret, mac, raw):
        raise SideArtifactRejected("side attestation mismatch")
    claims = json.loads(raw)
    with path.open("rb") as source:
        data = source.read(SIDE_MAX_BYTES + 1)
    if len(data) > SIDE_MAX_BYTES:
        raise SideArtifactRejected("side artifact too large")
    if (
        claims.get("revisionId") != revision_id
        or claims.get("name") != name
        or claims.get("sha256") != hashlib.sha256(data).hexdigest()
    ):
        raise SideArtifactRejected("side artifact sha mismatch")
    if name == "thumbnail.jpg" and not _jpeg_has_frame(data):
        raise SideArtifactRejected("thumbnail is not a verified jpeg")
    return data


def read_thumbnail(origin: lib_origin.Origin) -> tuple[bytes, str]:
    path = origin.cache / "thumbnail.jpg"
    if path.is_file() and _jpeg_has_frame(path.read_bytes()):
        return path.read_bytes(), "ready"
    raise SideArtifactMissing("thumbnail.jpg")


_THUMBNAIL_JOBS: list[threading.Thread] = []


def schedule_thumbnail(
    origin: lib_origin.Origin,
    duration_seconds: float,
    cache: Path | None = None,
    secret: bytes | None = None,
    revision_id: str | None = None,
) -> None:
    def run() -> None:
        # Reuse this deferred worker: prepare startup continuity before its thumbnail.
        if revision_id and len(origin.segments) > 1:
            try:
                origin.ensure(1)
            except Exception as exc:
                _log_failed("revision-prefetch", exc, rev=revision_id, kind="seg/1.m4s")
        for delay in (0.0, 0.25, 0.5, 1.0):
            if delay:
                time.sleep(delay)
            try:
                if cache is not None and secret is not None and revision_id:
                    dest = _side_dir(cache, revision_id) / "thumbnail.jpg"
                    _thumbnail(origin, dest, duration_seconds)
                    data = dest.read_bytes()
                    if not _jpeg_has_frame(data):
                        raise RuntimeError("thumbnail is not a verified jpeg")
                    write_signed_side(secret, cache, revision_id, "thumbnail.jpg", data)
                    return
                dest = origin.cache / "thumbnail.jpg"
                _thumbnail(origin, dest, duration_seconds)
                return
            except Exception:
                continue

    thread = threading.Thread(target=run, daemon=True)
    _THUMBNAIL_JOBS.append(thread)
    thread.start()


def drain_thumbnails() -> None:
    for thread in list(_THUMBNAIL_JOBS):
        thread.join(timeout=30)


THUMBNAIL_MIN_KEEP_SECONDS = 1.0


def _thumbnail_frame(origin: lib_origin.Origin) -> tuple[int, float]:
    """(segment index, seek seconds within it) of the first kept frame of the
    first keep range lasting >= THUMBNAIL_MIN_KEEP_SECONDS; (0, 0) otherwise.
    A sub-second sliver of the uncut start must not become the share image."""
    tb = origin.profile.timescale
    for range_index, item in enumerate(origin.ranges):
        if float(item["end"]) - float(item["start"]) < THUMBNAIL_MIN_KEEP_SECONDS:
            continue
        for segment in origin.segments:
            for frame in segment.frames:
                if frame.range_index == range_index:
                    return segment.index, (frame.out_pts - segment.out_pts) / tb
        break
    return 0, 0.0


def _thumbnail(origin: lib_origin.Origin, dest: Path, duration_seconds: float) -> None:
    init = origin.ensure_init()
    index, offset = _thumbnail_frame(origin)
    blob = init + _without_styp(origin.ensure(index))
    seek = ["-ss", f"{offset:.6f}"] if offset > 0 else []
    tmp = dest.with_suffix(".in.mp4")
    atomic_write(tmp, blob, sync=False)
    result = limits.run_cmd(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-i", str(tmp), *seek, "-frames:v", "1", str(dest)],
        limits.FFMPEG_TIMEOUT_S,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if tmp.exists():
        tmp.unlink()
    if result.returncode or not dest.is_file():
        raise RuntimeError("thumbnail failed")
    bound = _bind_jpeg_duration(dest.read_bytes(), duration_seconds)
    atomic_write(dest, bound, sync=False)
    private(dest)


def _watch_prepare_connection(conn, slot: lib_origin.EncodeSlot) -> None:
    import select

    while not slot.done.wait(0.05):
        try:
            readable, _, _ = select.select([conn], [], [], 0)
        except (OSError, ValueError):
            slot.cancel("disconnect")
            return
        if not readable:
            continue
        try:
            peeked = conn.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT)
        except BlockingIOError:
            continue
        except OSError:
            slot.cancel("disconnect")
            return
        if peeked == b"":
            slot.cancel("disconnect")
            return


def _reject_overload(request) -> None:
    body = b"overloaded\n"
    raw = (
        b"HTTP/1.1 503 Service Unavailable\r\n"
        b"Content-Type: text/plain\r\n"
        b"Content-Length: " + str(len(body)).encode() + b"\r\n"
        b"Retry-After: " + limits.RETRY_AFTER_S.encode() + b"\r\n"
        b"Cache-Control: private, no-store\r\n"
        b"Referrer-Policy: no-referrer\r\n"
        b"Connection: close\r\n\r\n" + body
    )
    try:
        request.sendall(raw)
    except Exception:
        pass
    try:
        request.shutdown(socket.SHUT_RDWR)
    except Exception:
        pass
    request.close()


class BoundedHTTPServer(ThreadingHTTPServer):
    def __init__(self, server_address, request_handler, max_inflight: int) -> None:
        super().__init__(server_address, request_handler)
        self.admit = threading.BoundedSemaphore(max(1, max_inflight))
        self.admit_mezz = threading.BoundedSemaphore(1)
        # ponytail: 16 extra connections for bounded cache reads; resize only from measured demand.
        self.connections = threading.BoundedSemaphore(max(1, max_inflight) + 16 + 1)

    def process_request(self, request, client_address) -> None:
        if not self.connections.acquire(blocking=False):
            _reject_overload(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.connections.release()
            raise

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.connections.release()


def _reject_bad_media(path: Path) -> str | None:
    try:
        size = path.stat().st_size
    except OSError:
        return "bad media"
    if size < 8 or size > limits.MAX_SOURCE_BYTES:
        return "too large"
    box: dict = {}

    def run() -> None:
        try:
            from index import probe

            box["probe"] = probe(path)
        except Exception as exc:
            box["error"] = exc

    thread = threading.Thread(target=run, name="origin-probe", daemon=True)
    thread.start()
    thread.join(limits.probe_walk_timeout(path))
    if thread.is_alive() or "error" in box or "probe" not in box:
        return "undecodable"
    probed = box["probe"]
    if probed.width > limits.MAX_WIDTH or probed.height > limits.MAX_HEIGHT:
        return "resolution"
    if probed.packets and probed.timescale:
        ticks = max(row.pts + max(row.dur, 0) for row in probed.packets)
        if ticks / probed.timescale > limits.MAX_DURATION_S:
            return "duration"
    return None


def serve(app: OriginApp, host: str, port: int) -> ThreadingHTTPServer:
    if host == "0.0.0.0" and os.environ.get("ORIGIN_HOST_PUBLISH", "127.0.0.1") == "0.0.0.0":
        raise RuntimeError("refusing 0.0.0.0 host publish")

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 10

        def do_GET(self) -> None:
            self._dispatch("GET")

        def do_HEAD(self) -> None:
            self._dispatch("HEAD")

        def do_POST(self) -> None:
            raw_length = self.headers.get("Content-Length", "0")
            if re.fullmatch(r"[0-9]+", raw_length) is None:
                self._emit(400, b"bad content length", "text/plain", {})
                return
            digits = raw_length.lstrip("0") or "0"
            if len(digits) > 7 or (len(digits) == 7 and digits > "1000000"):
                self._emit(413, b"too large", "text/plain", {})
                return
            length = int(digits)
            if not httpd.admit.acquire(blocking=False):
                self._emit(503, b"overloaded\n", "text/plain", {"Retry-After": limits.RETRY_AFTER_S})
                return
            try:
                body = self.rfile.read(length) if length else b""
                headers = {key: value for key, value in self.headers.items()}
                headers["_body"] = body
                headers["_conn"] = self.connection
                self._dispatch_admitted("POST", headers)
            finally:
                httpd.admit.release()

        def _dispatch(self, method: str, headers=None) -> None:
            try:
                path = urlparse(self.path).path
                match = MEDIA_RE.fullmatch(path) or ARTIFACT_RE.fullmatch(path)
                mezz = method == "GET" and SOURCE_MEZZ_RE.fullmatch(path) is not None
            except ValueError:
                match = None
                mezz = False
            side = method in {"GET", "HEAD"} and match is not None and (
                match.groupdict().get("kind") or match.groupdict().get("name")
            ) in SIDE_CONTENT_TYPES
            admit = httpd.admit_mezz if mezz else httpd.admit
            if not side and not admit.acquire(blocking=False):
                self._emit(503, b"overloaded\n", "text/plain", {"Retry-After": limits.RETRY_AFTER_S})
                return
            try:
                self._dispatch_admitted(method, headers)
            finally:
                if not side:
                    admit.release()

        def _dispatch_admitted(self, method: str, headers=None) -> None:
            hdrs = headers if headers is not None else {key: value for key, value in self.headers.items()}
            started = time.perf_counter()
            try:
                status, body, content_type, extra = app.handle(method, self.path, hdrs)
            except Exception as exc:
                try:
                    _log_dispatch_failure(self.path, exc)
                except Exception:
                    pass
                status, body, content_type, extra = 500, b"unavailable", "text/plain", {"Cache-Control": NO_STORE}
            self._emit(status, body, content_type, extra)
            if os.environ.get("CAP_WORKER_TIMING") == "1":
                path = self.path.split("?", 1)[0]
                revision = re.search(r"/revisions/([^/]+)/", path)
                print("origin-request-timing " + json.dumps({"method": method, "endpoint": path.rsplit("/", 1)[-1], "revisionId": revision.group(1) if revision else None, "status": status, "ms": round((time.perf_counter() - started) * 1000, 3)}), flush=True)

        def _emit(self, status: int, body: bytes | StreamedBody, content_type: str, extra: dict) -> None:
            streamed = isinstance(body, StreamedBody)
            length = body.length if streamed else len(body)
            headers = dict(extra)
            headers.pop("Content-Length", None)
            headers.setdefault("Cache-Control", NO_STORE)
            headers.setdefault("Referrer-Policy", REFERRER)
            # Admission bounds connections; idle keep-alives must not hold slots.
            headers["Connection"] = "close"
            self.close_connection = True
            try:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(length))
                for key, value in headers.items():
                    self.send_header(key, value)
                self.end_headers()
                if self.command == "HEAD" or length == 0:
                    return
                if streamed:
                    for chunk in body:
                        self.wfile.write(chunk)
                    return
                if body:
                    self.wfile.write(body)
            except BrokenPipeError:
                return
            finally:
                if streamed:
                    body.close()

        def log_message(self, fmt: str, *args) -> None:
            return

    httpd = BoundedHTTPServer((host, port), Handler, app.max_inflight)
    thread = threading.Thread(target=httpd.serve_forever, name="instant-finish-origin", daemon=True)
    thread.start()
    return httpd


def main() -> None:
    host_publish = os.environ.get("ORIGIN_HOST_PUBLISH", "127.0.0.1")
    if host_publish == "0.0.0.0":
        raise SystemExit("refusing 0.0.0.0 host publish")
    from publication import MySQLPublication
    from storage import PresignedObjectStore, S3ObjectStore

    cache = Path(os.environ.get("ORIGIN_CACHE", "/var/cache/origin"))
    store = MySQLPublication(os.environ["ORIGIN_DATABASE_URL"])
    endpoint = os.environ.get("ORIGIN_OBJECT_URL_ENDPOINT")
    if endpoint:
        objects = PresignedObjectStore(endpoint, os.environ.get("REVISION_ORIGIN_SERVICE_SECRET", "").encode())
    else:
        objects = S3ObjectStore(
            os.environ["S3_INTERNAL_ENDPOINT"],
            os.environ.get("S3_BUCKET", "cap"),
            os.environ["S3_ACCESS_KEY"],
            os.environ["S3_SECRET_KEY"],
            os.environ.get("S3_REGION", "us-east-1"),
        )
    grant_keys = grant_mod.parse_key_ring(os.environ.get("REVISION_MEDIA_GRANT_KEYS", ""))
    service = os.environ.get("REVISION_ORIGIN_SERVICE_SECRET", "")
    if not grant_keys or len(service) < 32:
        raise SystemExit("revision grant ring and origin service secret are required")
    app = OriginApp(
        store,
        objects,
        cache,
        grant_keys,
        service.encode(),
    )
    bind = os.environ.get("ORIGIN_BIND", "0.0.0.0")
    port = int(os.environ.get("ORIGIN_PORT", "3020"))
    httpd = serve(app, bind, port)
    stop = threading.Event()
    if endpoint and os.environ.get("ORIGIN_SOURCE_CACHE_EVICTION") != "off":
        threading.Thread(target=app.source_cache.run, args=(stop,), name="source-cache-sweep", daemon=True).start()
    try:
        stop.wait()
    finally:
        stop.set()
        httpd.shutdown()


if __name__ == "__main__":
    main()
