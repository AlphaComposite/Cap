from __future__ import annotations

import hashlib
import json
import math
import os
import re
import select
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import weakref
from collections import Counter
from contextlib import ExitStack, contextmanager, nullcontext
from itertools import islice
from pathlib import Path
from urllib.parse import urlencode

import lib_audio
import lib_origin
import service_auth
from mezzanine import load_source_bind
from storage import atomic_write, sha256_file

MEZZ_FILES = (
    "mezz.mp4", "mezz.source-bind.json", "mezz.prep.json", "mezz.keyframes.json", "mezz.frames.json",
)
HOT_SECONDS = 14 * 24 * 60 * 60
LAST_USE = ".last-use.json"
RESTORED = ".restored.json"
RESTORE_SECONDS = 20 * 60
SWEEP_SECONDS = 5 * 60
HEX = re.compile(r"[a-f0-9]{64}")
CACHE_ID = re.compile(r"[A-Za-z0-9_-]{8,128}")
PENDING_PREFIX = "pending-evict-"
TRASH_PREFIX = "evict-v3-"
FINGERPRINT = "original.fingerprint.json"


class SourceRestoreUnavailable(RuntimeError):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _json(path: Path) -> dict:
    with path.open("rb") as stream:
        data = stream.read(65537)
    if len(data) > 65536:
        raise ValueError("source cache record too large")
    value = json.loads(data)
    if not isinstance(value, dict):
        raise ValueError("invalid source cache record")
    return value


def _sync(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _record(path: Path, value: dict, *, durable: bool = False) -> None:
    data = json.dumps(value, separators=(",", ":")).encode()
    if len(data) > 65536:
        raise ValueError("source cache record too large")
    atomic_write(path, data, sync=durable)
    if durable:
        _sync(path.parent)
        _sync(path.parent.parent)


def _pin(value: dict) -> bool:
    return (isinstance(value.get("versionId"), str) and value["versionId"] not in {"", "null"}
            and type(value.get("size")) is int and value["size"] > 0
            and HEX.fullmatch(value.get("sha256") or "") is not None)


def _identity(info: os.stat_result) -> tuple:
    return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _snapshot(root: Path) -> dict:
    files = {root: _identity(root.lstat())}
    if not stat.S_ISDIR(files[root][2]):
        raise ValueError("source cache is not a directory")
    with os.scandir(root) as entries:
        for entry in islice(entries, 129):
            info = entry.stat(follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or len(files) > 128:
                raise ValueError("unexpected source cache member")
            files[root / entry.name] = _identity(info)
    return files


def _open_or_mapped(files: dict) -> bool:
    inodes = {(os.major(dev), os.minor(dev), ino) for dev, ino, *_ in files.values()}
    for entry in Path("/proc/self/fd").iterdir():
        try:
            info = entry.stat()
        except FileNotFoundError:
            continue
        if (os.major(info.st_dev), os.minor(info.st_dev), info.st_ino) in inodes:
            return True
    with Path("/proc/self/maps").open() as maps:
        for line in maps:
            _, _, _, dev, inode, *_ = line.split(maxsplit=5)
            major, minor = dev.split(":")
            if (int(major, 16), int(minor, 16), int(inode)) in inodes:
                return True
    with Path("/proc/locks").open() as locks:
        for line in locks:
            fields = line.split()
            major, minor, inode = fields[6 if fields[1] == "->" else 5].split(":")
            if (int(major, 16), int(minor, 16), int(inode)) in inodes:
                return True
    return False


def _pcm_identity(record: dict) -> dict:
    rate = record["input_rate"]
    if (not lib_audio._supported_input_rate(rate) or record["resampled_from"] != (None if rate == lib_audio.SR else rate)
            or type(record["samples"]) is not int or record["samples"] <= 0
            or record["audio_stream"] != lib_audio._PRESENTATION_AUDIO_STREAM
            or not HEX.fullmatch(record["pcm_sha256"])):
        raise ValueError("invalid retained PCM record")
    return {key: record[key] for key in ("pcm_sha256", "samples", "input_rate", "resampled_from", "audio_stream")}


def _pcm_matches_mezz(root: Path, retained: dict, deadline: float) -> bool:
    source = root / ("mezz.mp4" if retained["source"] == "original.mp4" else retained["source"])
    if lib_audio.probe_audio_rate(source) != retained["input_rate"]:
        return False
    digest = hashlib.sha256()
    remaining = retained["samples"] * 8
    command = ["nice", "-n", "19", *lib_audio.presentation_decode_command(source, "pipe:1")]
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
        try:
            fd = process.stdout.fileno()
            while time.monotonic() < deadline:
                if not select.select([fd], [], [], max(0, deadline - time.monotonic()))[0]:
                    break
                chunk = os.read(fd, 1024 * 1024)
                if not chunk:
                    return (process.wait(timeout=max(0, deadline - time.monotonic())) == 0
                            and remaining == 0 and digest.hexdigest() == retained["pcm_sha256"])
                remaining -= len(chunk)
                if remaining < 0:
                    return False
                digest.update(chunk)
            return False
        finally:
            if process.poll() is None:
                process.kill()


def _audio_index_identity(record: dict) -> dict:
    return {key: value for key, value in record.items() if key != "prepare_ms"}


class SourceCache:
    def __init__(self, app) -> None:
        self.app = app
        self.active: Counter[str] = Counter()
        self.holders = weakref.WeakValueDictionary()
        self.restore_slot = threading.Lock()
        self.dirty: set[Path] = set()
        self.touching: set[Path] = set()
        self.cursor = None

    def root(self, cache_id: str) -> Path:
        if not CACHE_ID.fullmatch(cache_id):
            raise ValueError("invalid source cache directory")
        return self.app.cache / "sources" / cache_id

    def marker(self, cache_id: str) -> Path:
        return self.app.cache / "source-cache-receipts" / f"{cache_id}.json"

    def _use_lock(self, cache_id: str):
        return self.app._source_prepare_lock(f"use:{cache_id}")

    def touch_source(self, root: Path, *, only_missing: bool = False) -> None:
        self._touch(root, self._use_lock(root.name), only_missing=only_missing)

    def _touch(self, root: Path, lock, *, only_missing: bool = False) -> None:
        with lock:
            if (root in self.touching or not root.is_dir()
                    or (only_missing and (root / LAST_USE).exists())):
                return
            self.touching.add(root)
        try:
            self.touch(root)
        finally:
            with lock:
                self.touching.remove(root)

    def touch(self, root: Path) -> None:
        path = root / LAST_USE
        try:
            now = self.app.now()
            try:
                current = _json(path).get("at")
            except (OSError, ValueError):
                current = None
            if current != now or path in self.dirty:
                _record(path, {"at": now}, durable=True)
            self.dirty.discard(path)
        except OSError:
            self.dirty.add(path)
            try:
                path.unlink(missing_ok=True)
                _sync(path.parent)
            except OSError:
                pass
            print("source-cache last-use-write-failed", file=sys.stderr, flush=True)

    def old(self, root: Path) -> bool:
        try:
            at = _json(root / LAST_USE).get("at")
        except (OSError, ValueError):
            return False
        return (root / LAST_USE not in self.dirty and type(at) in {int, float}
                and 0 < at < self.app.now() - HOT_SECONDS)

    @contextmanager
    def use(self, video_id: str, cache_id: str, *, key=None, sha=None):
        lock = self._use_lock(cache_id)
        root = self.root(cache_id)
        with lock:
            resident = root.is_dir()
            restore = not resident and self.marker(cache_id).exists()
            self.active[cache_id] += 1
        try:
            if resident:
                self.touch_source(root)
            elif restore:
                self.restore(video_id, cache_id, key=key, sha=sha)
            yield root
        finally:
            with lock:
                self.active[cache_id] -= 1
                if not self.active[cache_id]:
                    del self.active[cache_id]

    def use_namespace(self, a1: str) -> None:
        if not HEX.fullmatch(a1):
            return
        self._touch(self.app.cache / "ns" / a1, self.app._source_prepare_lock(f"a1:{a1}"))

    def _web(self, params: dict):
        endpoint = os.environ.get("ORIGIN_OBJECT_URL_ENDPOINT", "").rstrip("/")
        if not endpoint:
            raise SourceRestoreUnavailable("web source cache endpoint unavailable")
        path = "/api/internal/origin/source-cache?" + urlencode(params)
        token = service_auth.sign_request(self.app.service_secret, "GET", path, audience="web-source-cache")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        return opener.open(urllib.request.Request(endpoint + path, headers={service_auth.SERVICE_HEADER: token}), timeout=15)

    def facts(self, video_id: str) -> dict:
        with self._web({"videoId": video_id}) as response:
            if response.status == 204:
                return {}
            data = response.read(65537)
            if len(data) > 65536:
                raise ValueError("source cache facts too large")
            return json.loads(data)

    def fetch(self, video_id: str, receipt: dict, name: str, dest: Path | None, deadline: float) -> None:
        pin = receipt["original"] if name == "original.mp4" else receipt["mezz"]["files"][name]
        if not _pin(pin):
            raise ValueError("invalid source cache file receipt")
        params = {"videoId": video_id, "name": name, "versionId": pin["versionId"],
                  "sha256": receipt["mezz"]["sha256"], "a1Digest": receipt["mezz"]["a1Digest"]}
        with self._web(params) as response:
            if response.status != 200 or int(response.headers["Content-Length"]) != pin["size"]:
                raise ValueError("source cache file length mismatch")
            digest = hashlib.sha256()
            remaining = pin["size"]
            with (os.fdopen(os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb")
                  if dest is not None else nullcontext()) as stream:
                while remaining:
                    if time.monotonic() > deadline:
                        raise TimeoutError("source cache transfer deadline exceeded")
                    chunk = response.read1(min(remaining, 1024 * 1024))
                    if not chunk:
                        raise ValueError("incomplete source cache file")
                    remaining -= len(chunk)
                    digest.update(chunk)
                    if stream is not None:
                        stream.write(chunk)
            if digest.hexdigest() != pin["sha256"]:
                raise ValueError("source cache file SHA-256 mismatch")

    def _check_restore_source(self, video_id: str, receipt: dict, key, sha) -> None:
        live = self.app.store.source(video_id)
        if (receipt["videoId"] != video_id or live is None or live.live_key != receipt["liveKey"]
                or (key is not None and key != live.live_key)
                or live.sha256 != receipt["mezz"]["sha256"] or (sha is not None and sha != live.sha256)):
            raise ValueError("source cache receipt no longer describes the live source")

    def restore(self, video_id: str, cache_id: str, *, key=None, sha=None) -> None:
        if not self.restore_slot.acquire(blocking=False):
            raise SourceRestoreUnavailable("source cache restore busy")
        temp = None
        try:
            root = self.root(cache_id)
            lock = self.app._source_prepare_lock(cache_id)
            with lock:
                if root.is_dir():
                    return
                marker = self.marker(cache_id)
                marker_identity = _identity(marker.stat())
            receipt = _json(marker)
            self._check_restore_source(video_id, receipt, key, sha)
            work = self.app.cache / "source-cache-work"
            work.mkdir(mode=0o700, exist_ok=True)
            temp = Path(tempfile.mkdtemp(prefix="restore-", dir=work))
            deadline = time.monotonic() + RESTORE_SECONDS
            for name in ("original.mp4", *MEZZ_FILES):
                self.fetch(video_id, receipt, name, temp / name, deadline)
            original, mezz = temp / "original.mp4", temp / "mezz.mp4"
            expected = receipt["mezz"]
            a1 = sha256_file(mezz)
            bind = load_source_bind(mezz)
            if (a1 != expected["a1Digest"] or bind["mezz_sha256"] != a1
                    or bind["source_sha256"] != expected["sha256"]):
                raise ValueError("restored source binding mismatch")
            lib_origin.load_keyframes(mezz, a1)
            lib_origin.source_end_ticks(*lib_origin.load_frames(mezz))
            self._restore_audio(original, mezz, receipt["pcm"], receipt["audioIndex"])
            if "fingerprint" in receipt:
                _record(temp / FINGERPRINT, receipt["fingerprint"])
            _record(temp / RESTORED, {"liveKey": receipt["liveKey"], "sha256": expected["sha256"]})
            _record(temp / LAST_USE, {"at": self.app.now()})
            for path in temp.iterdir():
                _sync(path)
            _sync(temp)
            self._check_restore_source(video_id, receipt, key, sha)
            with lock:
                if _identity(marker.stat()) != marker_identity:
                    raise ValueError("source cache changed during restore")
                if root.is_dir():
                    return
                temp.rename(root)
            _sync(root.parent)
        except Exception as exc:
            print(f"source-cache restore-failed video={video_id} reason={type(exc).__name__}", file=sys.stderr, flush=True)
            raise SourceRestoreUnavailable("source cache restore unavailable or failed integrity verification") from exc
        finally:
            if temp is not None:
                lib_audio.drop_source_cache(temp)
                shutil.rmtree(temp, ignore_errors=True)
            self.restore_slot.release()

    def _restore_audio(self, original: Path, mezz: Path, retained: dict, audio_index: dict) -> None:
        audio = lib_audio.audio_source_for(original, mezz)
        if audio.name != retained["source"] or sha256_file(audio) != retained["source_sha256"]:
            raise ValueError("restored audio binding mismatch")
        decode = mezz if audio == original else audio
        rebuilt = lib_audio.prepare_presentation(decode)
        if _pcm_identity(rebuilt) != _pcm_identity(retained):
            raise ValueError("restored PCM record mismatch")
        if decode != audio:
            lib_audio.presentation_pcm_path(decode).rename(lib_audio.presentation_pcm_path(audio))
            lib_audio.presentation_meta_path(decode).unlink()
        _record(lib_audio.presentation_meta_path(audio), retained)
        rebuilt_index = lib_audio.build_audio_index(audio)
        if _audio_index_identity(rebuilt_index) != _audio_index_identity(audio_index):
            raise ValueError("restored audio index mismatch")
        _record(lib_audio.index_prep_path(audio), audio_index)

    def _read_pcm(self, root: Path, original_sha: str) -> dict:
        names = list(root.glob("*.ppcm.json"))
        if len(names) != 1:
            raise ValueError("source needs a single retained PCM record")
        retained = _json(names[0])
        name = retained["source"]
        if name not in {"original.mp4", f"silent-{original_sha[:32]}.m4a"}:
            raise ValueError("unexpected retained audio input")
        audio = root / name
        pcm = lib_audio.presentation_pcm_path(audio)
        if (names[0] != lib_audio.presentation_meta_path(audio) or retained["pcm"] != pcm.name
                or lib_audio._reusable_presentation(pcm, names[0], sha256_file(audio)) is None):
            raise ValueError("retained PCM invalid")
        _pcm_identity(retained)
        return retained

    def _prove_audio_index(self, original: Path, sha: str, work: Path) -> dict | None:
        prep = _json(lib_audio.index_prep_path(original))
        timing = prep.get("prepare_ms")
        if (type(timing) not in {int, float} or not math.isfinite(timing) or timing < 0
                or prep.get("source_sha256") != sha
                or prep.get("index_sha256") != sha256_file(lib_audio.index_path(original))):
            return None
        with tempfile.TemporaryDirectory(prefix="prove-", dir=work) as directory:
            target = Path(directory) / original.name
            target.symlink_to(original.resolve())
            try:
                rebuilt = lib_audio.build_audio_index(target)
            finally:
                lib_audio.drop_source_cache(target.parent)
        return prep if _audio_index_identity(rebuilt) == _audio_index_identity(prep) else None

    def _exports(self, a1: str, audio_sha: str) -> dict:
        parent = self.app.cache
        for component in ("ns", a1, audio_sha):
            parent /= component
            try:
                if not stat.S_ISDIR(parent.lstat().st_mode):
                    raise ValueError("unexpected download namespace")
            except FileNotFoundError:
                return {}
        paths = {}
        count = 0
        with os.scandir(parent) as revisions:
            for revision in revisions:
                count += 1
                if count > 128:
                    raise ValueError("source cache namespace exceeds sweep budget")
                if not HEX.fullmatch(revision.name):
                    continue
                if not revision.is_dir(follow_symlinks=False):
                    raise ValueError("unexpected download revision directory")
                with os.scandir(revision.path) as encoders:
                    for encoder in encoders:
                        count += 1
                        if count > 128:
                            raise ValueError("source cache namespace exceeds sweep budget")
                        if not HEX.fullmatch(encoder.name):
                            continue
                        if not encoder.is_dir(follow_symlinks=False):
                            raise ValueError("unexpected download encoder directory")
                        for name in ("download.mp4", "download.mp4.bind.json"):
                            path = Path(encoder.path) / name
                            try:
                                info = path.lstat()
                            except FileNotFoundError:
                                continue
                            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                                raise ValueError("unexpected download cache member")
                            paths[path] = _identity(info)
        return paths

    def _proved_exports(self, exports: dict, pin: dict | None) -> bool:
        if not exports:
            return True
        if not pin or not _pin(pin) or len(exports) != 2:
            return False
        parts = pin.get("namespace", "").split("/")
        if len(parts) != 4 or not all(HEX.fullmatch(part) for part in parts):
            return False
        download = self.app.cache.joinpath("ns", *parts, "download.mp4")
        bind = lib_origin.sidecar_path(download)
        if download not in exports or bind not in exports:
            return False
        identity = {key: pin[key] for key in ("namespace", "size", "sha256")}
        return (exports[download][3] == pin["size"] and _json(bind) == identity
                and sha256_file(download) == pin["sha256"])

    def _drop_holders(self, root: Path, a1: str, exports: bool) -> bool:
        def uses_source(origin):
            return origin.mezz.parent == root or (exports and origin.mezz_sha256 == a1)

        if not self.app._lock.acquire(blocking=False):
            return False
        try:
            for key in [key for key, (origin, _) in self.app._origins.items() if uses_source(origin)]:
                self.app._origins.pop(key)
            return not any(uses_source(holder) for holder in list(self.holders.values()))
        finally:
            self.app._lock.release()

    def evict(self, video_id: str, cache_id: str, facts: dict, *, deadline: float | None = None) -> tuple[str, int]:
        if deadline is None:
            deadline = time.monotonic() + SWEEP_SECONDS
        root = self.root(cache_id)
        lock = self.app._source_prepare_lock(cache_id)
        report = os.environ.get("ORIGIN_SOURCE_CACHE_EVICTION") != "delete"
        if not lock.acquire(blocking=False):
            return "in-flight", 0
        try:
            if self.active.get(cache_id) or lib_origin.source_encode_active(video_id):
                return "in-flight", 0
        finally:
            lock.release()

        if not root.is_dir():
            return "absent", 0
        self.touch_source(root, only_missing=True)
        before = _snapshot(root)
        if not self.old(root):
            return "last-use", 0
        if not facts.get("currentHls"):
            return "no-verified-hls", 0
        mezz = facts.get("mezz")
        if not mezz or mezz.get("validation") != "verified":
            return "no-mezz-receipt", 0
        a1 = mezz["a1Digest"]
        sha = mezz["sha256"]
        if (not HEX.fullmatch(a1) or not HEX.fullmatch(sha) or set(mezz["files"]) != set(MEZZ_FILES)
                or not all(_pin(pin) for pin in mezz["files"].values()) or mezz["files"]["mezz.mp4"]["sha256"] != a1):
            return "receipt-mismatch", 0
        original = facts.get("original")
        if not original or not _pin(original) or original["sha256"] != sha:
            return "no-pinned-original-or-relocating", 0

        live_key = facts["liveKey"]
        live_id = hashlib.sha256(live_key.encode()).hexdigest()[:32]
        duplicate_key = next((key for key in facts.get("oldKeys", [])
                              if hashlib.sha256(key.encode()).hexdigest()[:32] == cache_id), None)
        if cache_id != live_id and duplicate_key is None:
            return "unrecognized-cache-id", 0
        receipt = {"videoId": video_id, "liveKey": live_key, "mezz": mezz, "original": original}
        original_path = root / "original.mp4"
        members = {**mezz["files"], original_path.name: original}
        derived = {lib_audio.index_path(original_path), lib_audio.index_prep_path(original_path),
                   lib_audio.presentation_pcm_path(original_path), lib_audio.presentation_meta_path(original_path)}
        required = {root / name for name in members} | derived | {root, root / LAST_USE}
        silent = root / f"silent-{sha[:32]}.m4a"
        if silent in before:
            return "silent-audio", 0
        if before.keys() - (required | {root / RESTORED, root / FINGERPRINT}):
            return "unknown-source-member", 0
        if not required.issubset(before):
            return "missing-source-member", 0
        if set(_json(root / LAST_USE)) != {"at"}:
            return "unknown-source-member", 0
        if root / RESTORED in before and _json(root / RESTORED) != {"liveKey": live_key, "sha256": sha}:
            return "receipt-mismatch", 0
        if root / FINGERPRINT in before:
            fingerprint = _json(root / FINGERPRINT)
            if (fingerprint.keys() != {"etag", "version", "size"} or fingerprint["size"] != original["size"]
                    or any(value is not None and not isinstance(value, str)
                           for value in (fingerprint["etag"], fingerprint["version"]))):
                return "receipt-mismatch", 0
            receipt["fingerprint"] = fingerprint
        for name, member in members.items():
            path = root / name
            if before[path][3] != member["size"] or sha256_file(path) != member["sha256"]:
                return "receipt-mismatch", 0
        bind = load_source_bind(root / "mezz.mp4")
        if bind.get("mezz_sha256") != a1 or bind.get("source_sha256") != sha:
            return "receipt-mismatch", 0
        receipt["pcm"] = self._read_pcm(root, sha)
        exports = self._exports(a1, receipt["pcm"]["source_sha256"])
        if exports and (duplicate_key is not None or not self._proved_exports(exports, facts.get("download"))):
            return "download-unproven", 0
        if not _pcm_matches_mezz(root, receipt["pcm"], deadline):
            return "pcm-not-reproducible", 0
        work = self.app.cache / "source-cache-work"
        work.mkdir(mode=0o700, exist_ok=True)
        receipt["audioIndex"] = self._prove_audio_index(original_path, sha, work)
        if receipt["audioIndex"] is None:
            return "audio-index-not-reproducible", 0
        self.fetch(video_id, receipt, "original.mp4", None, deadline)

        def eligible():
            return (self.facts(video_id) == facts
                    and self.app.store.eviction_eligible(video_id, facts, duplicate_key)
                    and time.monotonic() < deadline)

        if not eligible():
            return "eligibility-changed", 0

        nsroot = self.app.cache / "ns" / a1
        nsuse = nsroot / LAST_USE
        nslock = self.app._source_prepare_lock(f"a1:{a1}")
        use_lock = self._use_lock(cache_id)
        ns_identity = None
        if exports:
            self._touch(nsroot, nslock, only_missing=True)
            ns_identity = _identity(nsuse.lstat())
            if not self.old(nsroot):
                return "download-last-use", 0
        freed = sum(identity[3] for path, identity in (before | exports).items() if path != root)
        trash = None
        if not report:
            _record(self.marker(cache_id), receipt, durable=True)
            trash = Path(tempfile.mkdtemp(prefix=PENDING_PREFIX, dir=work))
        moved = {}
        confirmed = False
        try:
            for _ in range(2):
                with ExitStack() as locks:
                    for local_lock, busy in ((lock, "in-flight"), (nslock, "namespace-busy"), (use_lock, "in-flight")):
                        if not local_lock.acquire(blocking=False):
                            return busy, 0
                        locks.callback(local_lock.release)
                    if self.active.get(cache_id) or root in self.touching or lib_origin.source_encode_active(video_id):
                        return "in-flight", 0
                    if root / LAST_USE in self.dirty or before != _snapshot(root):
                        return "source-changed", 0
                    if exports != self._exports(a1, receipt["pcm"]["source_sha256"]):
                        return "download-changed", 0
                    if exports and (nsroot in self.touching or nsuse in self.dirty
                                    or ns_identity != _identity(nsuse.lstat())):
                        return "download-last-use", 0
                    if not self._drop_holders(root, a1, bool(exports)):
                        return "in-memory", 0
                    dropped, decoder = lib_origin.drop_source_cache(root)
                    if not dropped:
                        return "in-memory", 0
                    if decoder is None:
                        if _open_or_mapped(before | exports):
                            return "open-mapped-or-locked", 0
                        if time.monotonic() >= deadline:
                            return "eligibility-changed", 0
                        if trash is None:
                            return "would-evict", freed
                        moved[root] = root.rename(trash / "source")
                        for index, path in enumerate(exports):
                            moved[path] = path.rename(trash / str(index))
                        break
                decoder.close()
            else:
                return "in-memory", 0
            parents = {path.parent for path in moved}
            for directory in parents | {trash, work}:
                _sync(directory)
            try:
                confirmed = eligible()
            except Exception:
                return "eligibility-unavailable", 0
            if not confirmed:
                return "eligibility-changed", 0
        finally:
            if trash is not None and not confirmed:
                if moved:
                    with lock, nslock, use_lock:
                        if not os.path.lexists(root):
                            moved[root].rename(root)
                            del moved[root]
                        if (moved and root not in moved and nsroot not in self.touching and nsuse not in self.dirty
                                and nsuse.exists() and ns_identity == _identity(nsuse.lstat())
                                and all(not os.path.lexists(path) for path in moved)):
                            for path, saved in list(moved.items()):
                                saved.rename(path)
                                del moved[path]
                    for directory in {root.parent, trash, work, *(path.parent for path in exports)}:
                        _sync(directory)
                if not moved:
                    trash.rmdir()
        committed = trash.with_name(TRASH_PREFIX + trash.name.removeprefix(PENDING_PREFIX))
        trash.rename(committed)
        _sync(work)
        shutil.rmtree(committed)
        return "evicted", freed

    def sweep(self) -> None:
        work = self.app.cache / "source-cache-work"
        if os.environ.get("ORIGIN_SOURCE_CACHE_EVICTION") == "delete" and work.is_dir():
            with os.scandir(work) as entries:
                for entry in islice(entries, 4):
                    if entry.name.startswith(TRASH_PREFIX) and entry.is_dir(follow_symlinks=False):
                        try:
                            shutil.rmtree(entry.path)
                        except OSError as exc:
                            print(f"source-cache delete-retry-failed reason={type(exc).__name__}", file=sys.stderr, flush=True)
        mapped = self.app.cache / "by-video"
        if self.cursor is None:
            if not mapped.is_dir():
                return
            self.cursor = os.scandir(mapped)
        totals = Counter()
        sizes = Counter()
        deadline = time.monotonic() + SWEEP_SECONDS
        for _ in range(4):
            if time.monotonic() >= deadline:
                break
            entry = next(self.cursor, None)
            if entry is None:
                self.cursor.close()
                self.cursor = None
                break
            if not entry.name.endswith(".json") or not entry.is_file(follow_symlinks=False):
                continue
            video_id = entry.name.removesuffix(".json")
            if not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", video_id):
                continue
            try:
                row = _json(Path(entry.path))
                facts = self.facts(video_id)
                live = facts.get("liveKey")
                if not live or row["sourceKey"] != live:
                    continue
                live_id = hashlib.sha256(live.encode()).hexdigest()[:32]
                if row["cacheId"] != live_id:
                    totals["unrecognized-cache-id"] += 1
                    continue
                ids = [live_id]
                for key in facts.get("oldKeys", []):
                    cache_id = hashlib.sha256(key.encode()).hexdigest()[:32]
                    if cache_id not in ids:
                        ids.append(cache_id)
                for cache_id in ids:
                    try:
                        reason, size = self.evict(video_id, cache_id, facts, deadline=deadline)
                        totals[reason] += 1
                        sizes[reason] += size
                    except Exception as exc:
                        totals[type(exc).__name__] += 1
            except Exception as exc:
                totals[type(exc).__name__] += 1
        if totals:
            print("source-cache sweep " + json.dumps({"counts": totals, "bytes": sizes}), file=sys.stderr, flush=True)

    def run(self, stop: threading.Event) -> None:
        while not stop.wait(60):
            try:
                self.sweep()
            except Exception as exc:
                print(f"source-cache sweep-failed reason={type(exc).__name__}", file=sys.stderr, flush=True)
