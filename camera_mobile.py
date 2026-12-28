"""Short-lived, camera-scoped HLS sessions for native clients.

The normal bearer token is never embedded in a media URL. Playback tickets
are random, in-memory, read-only, bounded and expire on idle or shutdown.
"""
from __future__ import annotations

import re
import secrets
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from starlette.responses import JSONResponse, Response
from camera_streams import input_args

TICKET = re.compile(r"[0-9a-f]{64}\Z")
MEDIA = re.compile(r"(?:index\.m3u8|seg[0-9]{9}\.ts)\Z")
IDLE_SECONDS = 75
MAX_AGE_SECONDS = 12 * 3600
MAX_MEDIA = 4 * 1024 * 1024


@dataclass
class Session:
    camera: str
    root: tempfile.TemporaryDirectory
    proc: subprocess.Popen
    created: float
    touched: float


class MobileStreams:
    def __init__(self, shared):
        self.shared = shared
        self.lock = threading.RLock()
        self.sessions = {}
        self.stop = threading.Event()
        self.worker = None

    def start(self):
        if self.worker is None:
            self.worker = threading.Thread(target=self._loop, daemon=True)
            self.worker.start()

    def _loop(self):
        while not self.stop.wait(3):
            self.reap()

    def close(self):
        self.stop.set()
        if self.worker:
            self.worker.join(timeout=5)
        with self.lock:
            for token in list(self.sessions):
                self._remove(token)

    def _remove(self, token):
        s = self.sessions.pop(token, None)
        if s:
            try:
                if s.proc.poll() is None:
                    s.proc.kill()
                s.proc.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                pass
            finally:
                s.root.cleanup()
                with self.shared.lock:
                    self.shared.active.discard(s.camera)

    def reap(self):
        now = time.monotonic()
        with self.lock:
            for token, s in list(self.sessions.items()):
                if (now-s.touched > IDLE_SECONDS or now-s.created > MAX_AGE_SECONDS
                        or s.proc.poll() is not None):
                    self._remove(token)

    def create(self, camera, audio):
        status = camera.status()
        if not status.get("ready"):
            raise ValueError("Waiting for camera video")
        args = input_args(camera, status, audio)
        cid = camera.cfg.id
        with self.lock:
            self.reap()
            with self.shared.lock:
                if cid in self.shared.active or len(self.shared.active) >= 2:
                    raise RuntimeError("Full-quality stream limit reached")
                self.shared.active.add(cid)
            root = None
            try:
                root = tempfile.TemporaryDirectory(prefix="momcozy-hls-")
                args += ["-f", "hls", "-hls_time", "2", "-hls_list_size", "5",
                         "-hls_delete_threshold", "2",
                         "-hls_flags", "delete_segments+independent_segments+temp_file+omit_endlist",
                         "-hls_segment_filename", str(Path(root.name)/"seg%09d.ts"),
                         str(Path(root.name)/"index.m3u8")]
                proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                token = secrets.token_hex(32)
                now = time.monotonic()
                self.sessions[token] = Session(cid, root, proc, now, now)
                return {"ticket": token, "path": "/api/mobile/hls/"+token+"/index.m3u8",
                        "idle_seconds": IDLE_SECONDS}
            except Exception:
                if root is not None:
                    root.cleanup()
                with self.shared.lock:
                    self.shared.active.discard(cid)
                raise

    def cancel(self, token):
        if TICKET.fullmatch(token):
            with self.lock:
                self._remove(token)

    def media(self, token, filename, headers):
        if not TICKET.fullmatch(token) or not MEDIA.fullmatch(filename):
            return JSONResponse({"error":"Unknown stream"}, status_code=404, headers=headers)
        with self.lock:
            # Reap in the worker so expired sessions are removed even without requests.
            s = self.sessions.get(token)
            now = time.monotonic()
            if (s is None or now-s.touched > IDLE_SECONDS or
                    now-s.created > MAX_AGE_SECONDS or s.proc.poll() is not None):
                return JSONResponse({"error":"Stream expired"}, status_code=404, headers=headers)
            path = Path(s.root.name)/filename
            if not path.is_file() or path.is_symlink():
                return JSONResponse({"error":"Waiting for media"},status_code=503,headers=headers)
            try:
                with path.open("rb") as f:
                    data = f.read(MAX_MEDIA+1)
                if not data or len(data)>MAX_MEDIA:
                    raise OSError()
            except OSError:
                return JSONResponse({"error":"Media unavailable"},status_code=503,headers=headers)
            s.touched = now
        return Response(data, media_type="application/vnd.apple.mpegurl" if filename.endswith(".m3u8") else "video/mp2t",
                        headers=headers)
