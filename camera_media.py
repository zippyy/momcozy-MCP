"""Private dashboard enrollment helpers and explicitly requested local timelapses."""
from __future__ import annotations

import concurrent.futures
import datetime as dt
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import tempfile
import threading
import time

PRIVATE = tuple(ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
MAX_CAMERAS = 8
CREDENTIAL_FIELDS = ("device_id", "local_key", "p2p_password", "uid")
MAX_FRAMES = 1440
# Reserve enough for both temporary JPEGs and the resulting MP4 per active job.
JOB_BYTES = 128 * 1024 * 1024
TOTAL_BYTES = 1024 * 1024 * 1024
MAX_RECORDINGS = 50
MAX_ACTIVE = 2
RECORDING_ID = re.compile(r"[0-9a-f]{24}\Z")


def stamp():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def private_dir(path):
    path = Path(path)
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink() or not path.is_dir() or path.stat().st_mode & 0o077:
        raise ValueError("Media or enrollment directory must be private (0700)")
    return path


def private_json(path, value):
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".pending-")
    try:
        with os.fdopen(fd, "w") as out:
            json.dump(value, out, indent=2)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def private_ipv4(value):
    if not isinstance(value, str):
        raise ValueError("Enter a private IPv4 camera address")
    addr = ipaddress.IPv4Address(value)
    if not any(addr in net for net in PRIVATE):
        raise ValueError("Enter a private IPv4 camera address")
    return str(addr)


def validate_credentials(value):
    if not isinstance(value, dict):
        raise ValueError("Import a camera credential JSON object")
    creds = {k: value.get(k) for k in CREDENTIAL_FIELDS}
    if any(not isinstance(v, str) or not v or len(v) > 1024 or
           any(ord(c) < 32 or ord(c) == 127 for c in v) for v in creds.values()):
        raise ValueError("Credentials require device_id, local_key, p2p_password and uid")
    if len(creds["local_key"].encode()) != 16:
        raise ValueError("Local key must be 16 bytes")
    return creds


class Discovery:
    """Only a user-selected small private subnet; candidates, not identification."""
    def __init__(self):
        self.lock = threading.Lock()

    @staticmethod
    def probe(ip):
        try:
            with socket.create_connection((ip, 6668), timeout=1):
                return ip
        except OSError:
            return None

    def scan(self, value):
        if not isinstance(value, str):
            raise ValueError("Enter a private IPv4 subnet (/24–/30)")
        net = ipaddress.IPv4Network(value, strict=True)
        if not 24 <= net.prefixlen <= 30 or not any(net.subnet_of(n) for n in PRIVATE):
            raise ValueError("Enter a private IPv4 subnet (/24–/30)")
        if not self.lock.acquire(blocking=False):
            raise RuntimeError("Discovery already running")
        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
                return [ip for ip in pool.map(self.probe, map(str, net.hosts())) if ip]
        finally:
            self.lock.release()


def time_settings(raw):
    if not isinstance(raw, dict) or set(raw) != {"interval_seconds", "duration_seconds", "fps"}:
        raise ValueError("Choose an interval, duration and playback FPS")
    interval, duration, fps = (raw[k] for k in ("interval_seconds", "duration_seconds", "fps"))
    if (any(type(n) is not int for n in (interval, duration, fps)) or
        not 5 <= interval <= 300 or not 60 <= duration <= 86400 or not 1 <= fps <= 30 or
        (duration + interval - 1) // interval > MAX_FRAMES):
        raise ValueError("Interval 5–300 s, duration 1 min–24 h, FPS 1–30, max 1440 frames")
    return dict(raw)


class Timelapses:
    """Bounded local recording sessions, no audio or automatic cloud upload."""
    def __init__(self, root, cameras):
        self.root = private_dir(root)
        self.cameras = cameras
        self.lock = threading.RLock()
        self.records = {}
        self.workers = {}
        self.shutdown = threading.Event()
        for path in self.root.iterdir():
            if not RECORDING_ID.fullmatch(path.name) or path.is_symlink() or not path.is_dir():
                continue
            try:
                record = json.loads((path / "record.json").read_text())
                if record["id"] != path.name or not isinstance(record["camera_id"], str):
                    continue
                video = path / "video.mp4"
                # Interrupted recordings don't masquerade as a completed clip.
                if record["state"] not in ("complete", "failed", "interrupted") or (
                    record["state"] == "complete" and (not video.is_file() or video.is_symlink())):
                    record.update(state="interrupted", error="Service restarted before recording completed", bytes=0,
                                  ended_at=stamp())
                if record["state"] != "complete":
                    video.unlink(missing_ok=True)
                else:
                    record["bytes"] = video.stat().st_size
                shutil.rmtree(path / "frames", ignore_errors=True)
                self.records[path.name] = record
                private_json(path / "record.json", record)
            except (OSError, ValueError, KeyError, TypeError):
                # Retain unknown files rather than deleting user data.
                continue

    def list(self, cid):
        with self.lock:
            return sorted((dict(r) for r in self.records.values() if r["camera_id"] == cid),
                          key=lambda r: r.get("started_at", ""), reverse=True)

    def _usage(self):
        # Include orphaned files in the recording root when enforcing the disk budget.
        size = 0
        for base, _, files in os.walk(self.root, followlinks=False):
            for name in files:
                p = Path(base) / name
                if not p.is_symlink():
                    try:
                        size += p.stat().st_size
                    except FileNotFoundError:
                        pass
        return size

    def start(self, cid, raw):
        options = time_settings(raw)
        with self.lock:
            if self.shutdown.is_set() or cid not in self.cameras:
                raise ValueError("Camera unavailable")
            if any(self.records[rid]["camera_id"] == cid for rid in self.workers):
                raise ValueError("This camera already has a recording")
            if len(self.workers) >= MAX_ACTIVE or len(self.records) >= MAX_RECORDINGS:
                raise ValueError("Recording limit reached; finish or delete a recording")
            if self._usage() + (len(self.workers) + 1) * JOB_BYTES * 2 > TOTAL_BYTES:
                raise ValueError("Timelapse storage limit reached; delete recordings")
            if shutil.disk_usage(self.root).free < (len(self.workers) + 1) * JOB_BYTES * 2:
                raise ValueError("Not enough free disk space")
            rid = secrets.token_hex(12)
            path = private_dir(self.root / rid)
            private_dir(path / "frames")
            record = dict(id=rid, camera_id=cid, state="recording", started_at=stamp(),
                          ended_at=None, frames=0, skipped=0, bytes=0, error=None, **options)
            private_json(path / "record.json", record)
            stop = threading.Event()
            thread = threading.Thread(target=self._record, args=(rid, stop), daemon=True)
            self.records[rid] = record
            self.workers[rid] = (stop, thread)
            thread.start()
            return dict(record)

    def _set(self, rid, **values):
        with self.lock:
            self.records[rid].update(values)
            private_json(self.root / rid / "record.json", self.records[rid])

    def _record(self, rid, stop):
        record = dict(self.records[rid])
        camera = self.cameras[record["camera_id"]]
        path = self.root / rid
        frames = path / "frames"
        count = skipped = size = 0
        end = time.monotonic() + record["duration_seconds"]
        next_sample = time.monotonic()
        error = None
        state = "failed"
        try:
            while not stop.is_set() and not self.shutdown.is_set() and count < MAX_FRAMES:
                now = time.monotonic()
                if now >= end:
                    break
                if next_sample > now:
                    stop.wait(min(next_sample-now, end-now))
                    continue
                try:
                    jpg = camera.snapshot()
                    if not (0 < len(jpg) <= 4_000_000 and jpg.startswith(b"\xff\xd8") and jpg.endswith(b"\xff\xd9")):
                        raise RuntimeError("Invalid JPEG")
                except Exception:
                    skipped += 1
                else:
                    if size + len(jpg) > JOB_BYTES:
                        error = "Recording reached its temporary storage limit"
                        break
                    if self.shutdown.is_set():
                        break
                    file = frames / f"{count:06d}.jpg"
                    with file.open("xb") as stream:
                        stream.write(jpg)
                    file.chmod(0o600)
                    size += len(jpg)
                    count += 1
                self._set(rid, frames=count, skipped=skipped)
                next_sample += record["interval_seconds"]
                # Don't catch up with bursts of stale samples after a reconnect.
                while next_sample < time.monotonic():
                    if next_sample < end:
                        skipped += 1
                    next_sample += record["interval_seconds"]
            if self.shutdown.is_set():
                state, error = "interrupted", "Service stopped before recording completed"
            elif count == 0:
                error = "No fresh frames were captured"
            else:
                self._set(rid, state="encoding", frames=count, skipped=skipped)
                video = path / "video.mp4"
                self.encode(frames, video, record["fps"])
                if not video.is_file() or not 0 < video.stat().st_size <= JOB_BYTES:
                    raise RuntimeError("Invalid encoded video size")
                # A size-limited encode must not silently return only part of the clip.
                frame_count = subprocess.check_output(
                    ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                     "stream=nb_frames", "-of", "default=noprint_wrappers=1:nokey=1", str(video)],
                    timeout=15, stderr=subprocess.DEVNULL).strip()
                if frame_count != str(count).encode():
                    raise RuntimeError("Incomplete encoded clip")
                video.chmod(0o600)
                state = "complete"
                size = video.stat().st_size
        except Exception:
            state, error = "failed", "Timelapse capture or encoding failed"
        finally:
            if state != "complete":
                (path / "video.mp4").unlink(missing_ok=True)
                size = 0
            shutil.rmtree(frames, ignore_errors=True)
            try:
                self._set(rid, state=state, frames=count, skipped=skipped, bytes=size,
                          ended_at=stamp(), error=error)
            finally:
                with self.lock:
                    self.workers.pop(rid, None)

    @staticmethod
    def encode(frames, video, fps):
        # Image sequence is generated by us; no user path, URL or filter enters FFmpeg.
        subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-xerror",
                        "-framerate", str(fps), "-start_number", "0", "-i", str(frames / "%06d.jpg"),
                        "-an", "-vf", "scale=960:540:force_original_aspect_ratio=decrease,"
                        "pad=960:540:(ow-iw)/2:(oh-ih)/2,format=yuv420p",
                        "-c:v", "libx264", "-preset", "fast", "-crf", "26", "-threads", "2",
                        "-movflags", "+faststart", "-fs", str(JOB_BYTES), str(video)],
                       timeout=180, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def _get(self, cid, rid):
        if not isinstance(rid, str) or not RECORDING_ID.fullmatch(rid):
            raise ValueError("Invalid recording")
        r = self.records.get(rid)
        if not r or r["camera_id"] != cid:
            raise ValueError("Unknown recording")
        return r

    def finish(self, cid, rid):
        with self.lock:
            r = self._get(cid, rid)
            if rid not in self.workers:
                raise ValueError("Recording is not running")
            self.workers[rid][0].set()
            return dict(r)

    def video(self, cid, rid):
        with self.lock:
            r = self._get(cid, rid)
            path = self.root / rid / "video.mp4"
            if r["state"] != "complete" or not path.is_file() or path.is_symlink():
                raise ValueError("Recording is not ready")
            return path

    def delete(self, cid, rid):
        with self.lock:
            self._get(cid, rid)
            if rid in self.workers:
                raise ValueError("Finish the recording before deleting")
            shutil.rmtree(self.root / rid)
            self.records.pop(rid)

    def stop(self):
        self.shutdown.set()
        with self.lock:
            workers = list(self.workers.values())
        for event, _ in workers:
            event.set()
        for _, thread in workers:
            thread.join(timeout=2)
