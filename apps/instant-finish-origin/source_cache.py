from __future__ import annotations

import ctypes
import errno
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
import uuid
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
PENDING_PREFIX = "pending-evict-v5-"
ACKING_PREFIX = "acking-evict-v5-"
TRASH_PREFIX = "evict-v5-"
RETAINED_PREFIX = "retained-evict-v5-"
# Journal names changed from v4 to v5 when the acknowledging step was added. No v4 build ever ran against a production
# cache, so recovery ignores v4 names entirely: it neither restores nor deletes them.
JOURNAL = "journal.json"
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


def _rename_back(saved: Path, original: Path) -> bool:
    renameat2 = ctypes.CDLL(None, use_errno=True).renameat2
    at_fdcwd, rename_noreplace = -100, 1
    if renameat2(at_fdcwd, os.fsencode(saved), at_fdcwd, os.fsencode(original), rename_noreplace) == 0:
        return True
    error = ctypes.get_errno()
    if error == errno.EEXIST:
        return False
    raise OSError(error, os.strerror(error), original)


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


def _fd_tables(proc: Path):
    # The leader's table, then every task's (threads can have their own, CLOSE_RANGE_UNSHARE). Streamed, so a caller
    # checking a deadline between items never waits for a whole directory listing.
    yield proc / "fd"
    try:
        with os.scandir(proc / "task") as tasks:
            for task in tasks:
                yield Path(task.path) / "fd"
    except FileNotFoundError:
        return


def _process_holds(proc: Path, inodes: set, expired=lambda: False) -> bool:
    # Raises ProcessLookupError/FileNotFoundError once the process has exited. Returns True (busy) as soon as
    # expired() does: checked for every task, descriptor and map line, with directories streamed by os.scandir.
    for table in _fd_tables(proc):
        if expired():
            return True
        try:
            with os.scandir(table) as entries:
                for entry in entries:
                    if expired():
                        return True
                    try:
                        info = entry.stat()
                    except FileNotFoundError:
                        continue
                    if (os.major(info.st_dev), os.minor(info.st_dev), info.st_ino) in inodes:
                        return True
        except (FileNotFoundError, ProcessLookupError):
            continue
    with (proc / "maps").open("rb") as maps:
        for line in maps:
            if expired():
                return True
            _, _, _, dev, inode, *_ = line.split(maxsplit=5)
            major, minor = dev.split(b":")
            if (int(major, 16), int(minor, 16), int(inode)) in inodes:
                return True
    return False


def _open_or_mapped(files: dict, deadline: float | None = None) -> bool:
    # Every process the origin can see (its own PID namespace in production), so media subprocesses that
    # outlive a use() block still count. A process that cannot be read counts as busy, and so does a scan that
    # reaches the sweep deadline before finishing (callers may hold admission locks).
    inodes = {(os.major(dev), os.minor(dev), ino) for dev, ino, *_ in files.values()}

    def expired() -> bool:
        return deadline is not None and time.monotonic() >= deadline

    with os.scandir("/proc") as procs:
        for entry in procs:
            if expired():
                return True
            if not entry.name.isdigit():
                continue
            try:
                if _process_holds(Path(entry.path), inodes, expired):
                    return True
            except (FileNotFoundError, ProcessLookupError):
                continue
            except Exception:
                return True
    with Path("/proc/locks").open() as locks:
        for line in locks:
            if expired():
                return True
            fields = line.split()
            major, minor, inode = fields[6 if fields[1] == "->" else 5].split(":")
            if (int(major, 16), int(minor, 16), int(inode)) in inodes:
                return True
    # A clear result always means the whole scan finished before the deadline.
    return expired()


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
        # restore-* temp dirs of in-flight restores; cleanup skips these and never takes restore_slot.
        self.restoring: set[str] = set()
        self.restoring_lock = threading.Lock()
        self.dirty: set[Path] = set()
        self.touching: set[Path] = set()
        self.epochs: Counter[str] = Counter()
        self.cursor = None

    def root(self, cache_id: str) -> Path:
        if not CACHE_ID.fullmatch(cache_id):
            raise ValueError("invalid source cache directory")
        return self.app.cache / "sources" / cache_id

    def marker(self, cache_id: str) -> Path:
        return self.app.cache / "source-cache-receipts" / f"{cache_id}.json"

    def _use_lock(self, cache_id: str):
        return self.app._source_prepare_lock(f"use:{cache_id}")

    def note_use(self, video_id: str) -> None:
        key = f"video-use:{video_id}"
        with self.app._source_prepare_lock(key):
            self.epochs[key] += 1

    def touch_source(self, root: Path, *, only_missing: bool = False) -> None:
        self._touch(root, f"use:{root.name}", only_missing=only_missing)

    def _touch(self, root: Path, key: str, *, only_missing: bool = False) -> None:
        lock = self.app._source_prepare_lock(key)
        with lock:
            if not only_missing:
                self.epochs[key] += 1
            if (root in self.touching or not root.is_dir()
                    or (only_missing and (root / LAST_USE).exists())):
                return
            if only_missing:
                self.epochs[key] += 1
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
        video_key = f"video-use:{video_id}"
        lock = self._use_lock(cache_id)
        root = self.root(cache_id)
        with self.app._source_prepare_lock(video_key), lock:
            self.epochs[video_key] += 1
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
        self._touch(self.app.cache / "ns" / a1, f"a1:{a1}")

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
        registered = None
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
            # Register the name before creating it, so concurrent temp cleanup can never remove this restore's dir.
            temp_name = f"restore-{uuid.uuid4().hex}"
            registered = temp_name
            with self.restoring_lock:
                self.restoring.add(temp_name)
            temp = work / temp_name
            temp.mkdir(mode=0o700)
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
            try:
                if temp is not None:
                    lib_audio.drop_source_cache(temp)
                    shutil.rmtree(temp, ignore_errors=True)
            finally:
                # Always unregister and free the slot, even if teardown raises; a leftover temp is then an
                # abandoned dir that the next recovery removes.
                if registered is not None:
                    with self.restoring_lock:
                        self.restoring.discard(registered)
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

    def _rollback(self, trash: Path) -> None:
        journal = _json(trash / JOURNAL)
        root = self.root(journal["cacheId"])
        a1 = journal["receipt"]["a1Digest"]
        paths = journal["paths"]
        if (not isinstance(paths, dict) or not HEX.fullmatch(a1)
                or paths.get("source") != str(root.relative_to(self.app.cache))
                or set(paths) not in ({"source"}, {"source", "0", "1"})):
            raise ValueError("invalid source cache detach journal")
        originals = {slot: self.app.cache / path for slot, path in paths.items()}
        for slot, original in originals.items():
            if slot != "source":
                parts = original.relative_to(self.app.cache).parts
                if (len(parts) != 6 or parts[:2] != ("ns", a1)
                        or not all(HEX.fullmatch(part) for part in parts[2:5])
                        or parts[-1] not in {"download.mp4", "download.mp4.bind.json"}):
                    raise ValueError("invalid source cache download path")
            parent = self.app.cache.resolve() / original.parent.relative_to(self.app.cache)
            if original.parent.resolve() != parent:
                raise ValueError("unexpected source cache parent")
        if len(set(originals.values())) != len(originals):
            raise ValueError("duplicate source cache download path")

        conflicts = []
        with (self.app._source_prepare_lock(root.name), self.app._source_prepare_lock(f"a1:{a1}"),
              self._use_lock(root.name)):
            for slot, original in originals.items():
                saved = trash / slot
                if os.path.lexists(saved) and not _rename_back(saved, original):
                    conflicts.append(slot)
        for parent in {path.parent for path in originals.values()}:
            _sync(parent)
        _sync(trash)
        if conflicts:
            name = trash.name.removeprefix(PENDING_PREFIX).removeprefix(ACKING_PREFIX)
            trash.rename(trash.with_name(RETAINED_PREFIX + name))
            print(f"source-cache rollback-conflict cache={root.name} members={','.join(conflicts)}",
                  file=sys.stderr, flush=True)
        else:
            (trash / JOURNAL).unlink()
            trash.rmdir()
        _sync(trash.parent)

    def _remove_abandoned_temps(self, work: Path, *, startup: bool) -> None:
        # A restore-* dir is abandoned unless an in-flight restore registered it (restores register the name before
        # creating the dir, and names are unique). prove-* dirs may belong to an in-flight eviction, so only startup
        # (nothing running) removes them. Cleanup never takes restore_slot, so it cannot turn a restore away.
        prefixes = ("restore-", "prove-") if startup else ("restore-",)
        with os.scandir(work) as entries:
            for entry in entries:
                if not (entry.name.startswith(prefixes) and entry.is_dir(follow_symlinks=False)):
                    continue
                with self.restoring_lock:
                    if entry.name in self.restoring:
                        continue
                try:
                    shutil.rmtree(entry.path)
                except OSError as exc:
                    print(f"source-cache temp-cleanup-failed dir={entry.name} reason={type(exc).__name__}",
                          file=sys.stderr, flush=True)

    def recover(self, *, startup: bool = False) -> None:
        work = self.app.cache / "source-cache-work"
        if not work.is_dir():
            return
        self._remove_abandoned_temps(work, startup=startup)
        with os.scandir(work) as entries:
            for entry in entries:
                if not entry.is_dir(follow_symlinks=False):
                    continue
                trash = Path(entry.path)
                try:
                    if entry.name.startswith((PENDING_PREFIX, ACKING_PREFIX)):
                        if (trash / JOURNAL).is_file():
                            self._rollback(trash)
                        else:
                            trash.rmdir()
                    elif entry.name.startswith(TRASH_PREFIX):
                        _sync(work)
                        shutil.rmtree(trash)
                except (OSError, ValueError, KeyError, TypeError) as exc:
                    print(f"source-cache recovery-failed journal={entry.name} reason={type(exc).__name__}",
                          file=sys.stderr, flush=True)

    def evict(self, video_id: str, cache_id: str, facts: dict, *, deadline: float | None = None) -> tuple[str, int]:
        if deadline is None:
            deadline = time.monotonic() + SWEEP_SECONDS
        root = self.root(cache_id)
        lock = self.app._source_prepare_lock(cache_id)
        video_key = f"video-use:{video_id}"
        video_lock = self.app._source_prepare_lock(video_key)
        use_key = f"use:{cache_id}"
        use_lock = self._use_lock(cache_id)
        with video_lock, use_lock:
            video_epoch = self.epochs[video_key]
            use_epoch = self.epochs[use_key]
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
        ns_key = f"a1:{a1}"
        nslock = self.app._source_prepare_lock(ns_key)
        with nslock:
            ns_epoch = self.epochs[ns_key]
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
        timestamped = {lib_audio.presentation_pcm_path(original_path, lib_audio.TIMESTAMPED_PCM),
                       lib_audio.presentation_meta_path(original_path, lib_audio.TIMESTAMPED_PCM)}
        silent = root / f"silent-{sha[:32]}.m4a"
        if silent in before:
            return "silent-audio", 0
        if before.keys() - (required | timestamped | {root / RESTORED, root / FINGERPRINT}):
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
        ns_identity = None
        if exports:
            self._touch(nsroot, ns_key, only_missing=True)
            ns_identity = _identity(nsuse.lstat())
            if not self.old(nsroot):
                return "download-last-use", 0
        freed = sum(identity[3] for path, identity in (before | exports).items() if path != root)
        trash = None
        detaching = False
        committed = None
        paths = {"source": root, **{str(index): path for index, path in enumerate(exports)}}

        def used():
            return (video_epoch != self.epochs[video_key] or use_epoch != self.epochs[use_key]
                    or (bool(exports) and ns_epoch != self.epochs[ns_key]))

        if not report:
            receipt_path = self.marker(cache_id)
            _record(receipt_path, receipt, durable=True)
            trash = Path(tempfile.mkdtemp(prefix=PENDING_PREFIX, dir=work))
        try:
            if trash is not None:
                _record(trash / JOURNAL, {
                    "cacheId": cache_id,
                    "receipt": {"videoId": video_id, "liveKey": live_key, "sha256": sha, "a1Digest": a1,
                                "recordSha256": sha256_file(receipt_path)},
                    "paths": {slot: str(path.relative_to(self.app.cache)) for slot, path in paths.items()},
                }, durable=True)
            for _ in range(2):
                with ExitStack() as locks:
                    for local_lock, busy in ((lock, "in-flight"), (nslock, "namespace-busy"),
                                             (video_lock, "in-flight"), (use_lock, "in-flight")):
                        if not local_lock.acquire(blocking=False):
                            return busy, 0
                        locks.callback(local_lock.release)
                    if self.active.get(cache_id) or root in self.touching or lib_origin.source_encode_active(video_id):
                        return "in-flight", 0
                    if root / LAST_USE in self.dirty or before != _snapshot(root) or used():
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
                        if _open_or_mapped(before | exports, deadline):
                            return "open-mapped-or-locked", 0
                        if time.monotonic() >= deadline:
                            return "eligibility-changed", 0
                        if trash is None:
                            return "would-evict", freed
                        detaching = True
                        for slot, path in paths.items():
                            path.rename(trash / slot)
                        break
                decoder.close()
            else:
                return "in-memory", 0
            _sync(trash)
            for directory in {path.parent for path in paths.values()}:
                _sync(directory)
            # Second scan after detach: the paths are gone, so nothing can newly open them; a holder that slipped
            # past the first scan (descriptor handoff, fork) is caught here and the detach is rolled back.
            if _open_or_mapped(before | exports, deadline):
                return "open-mapped-or-locked", 0
            try:
                confirmed = eligible()
            except Exception:
                return "eligibility-unavailable", 0
            if not confirmed:
                return "eligibility-changed", 0
            suffix = trash.name.removeprefix(PENDING_PREFIX)
            acking = trash.with_name(ACKING_PREFIX + suffix)
            commit = trash.with_name(TRASH_PREFIX + suffix)
            try:
                with (
                    self.app.store.eviction_commit(video_id, facts, duplicate_key) as commit_eligible,
                    ExitStack() as locks,
                ):
                    admission = (nslock, video_lock, use_lock) if exports else (video_lock, use_lock)
                    for local_lock in admission:
                        if not local_lock.acquire(blocking=False):
                            return "source-changed", 0
                        locks.callback(local_lock.release)
                    if (used() or self.active.get(cache_id) or lib_origin.source_encode_active(video_id)
                            or any(os.path.lexists(path) for path in paths.values())):
                        return "source-changed", 0
                    if not commit_eligible or time.monotonic() >= deadline:
                        return "eligibility-changed", 0
                    # Move to the acknowledging name while the FOR SHARE fence is held, so no publication change can
                    # commit between the eligibility read and this step. Recovery still treats the acknowledging name
                    # as reversible; only after MySQL acknowledges the fenced transaction may it become the
                    # committed name that recovery finishes deleting.
                    trash.rename(acking)
                    trash = acking
            except Exception:
                return "eligibility-unavailable", 0
            trash.rename(commit)
            try:
                _sync(work)
            except OSError:
                commit.rename(trash)
                raise
            committed = commit
        finally:
            if trash is not None and committed is None:
                if detaching and trash.exists():
                    self._rollback(trash)
                elif not detaching:
                    (trash / JOURNAL).unlink(missing_ok=True)
                    trash.rmdir()
        shutil.rmtree(committed)
        return "evicted", freed

    def sweep(self) -> None:
        self.recover()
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
