"""Authenticated full-rate fragmented MP4 and recording command construction.

All media inputs are the existing loopback-only bridge. No user supplied URL,
FFmpeg expression, or camera secret is passed to a subprocess.
"""
from __future__ import annotations

import asyncio
import re
import threading
from starlette.responses import StreamingResponse


def input_args(camera, status, audio=False):
    fps = status.get("fps", 25)
    if type(fps) is not int or not 1 <= fps <= 60:
        fps = 25
    if not re.fullmatch(r"http://127\.0\.0\.1:[0-9]{1,5}", camera.base):
        raise ValueError("Invalid local bridge")
    codec = camera.cfg.codec
    if codec not in ("hevc", "h264"):
        raise ValueError("Unsupported camera codec")
    args = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
            "-xerror", "-err_detect", "explode", "-filter_threads", "1", "-thread_queue_size", "256",
            "-rw_timeout", "12000000", "-analyzeduration", "1500000",
            "-probesize", "262144", "-f", codec, "-framerate", str(fps),
            "-i", camera.base + "/video." + codec]
    if audio:
        rate, channels = status.get("audio_sample_rate"), status.get("audio_channels")
        if not status.get("audio_ready") or type(rate) is not int or not 8000 <= rate <= 48000 or type(channels) is not int or channels not in (1, 2):
            raise ValueError("Camera audio is not ready")
        args += ["-thread_queue_size", "512", "-rw_timeout", "12000000",
                 "-f", "s16le", "-ar", str(rate), "-ac", str(channels),
                 "-i", camera.base + "/audio.pcm"]
    # H264/AAC in MP4 is widely supported, unlike raw HEVC on some browsers.
    # Keep original rate (up to 30 fps) and reduce higher resolutions to 720p.
    fps = min(fps, 30)
    args += ["-map", "0:v:0", "-vf", "scale=1280:720:force_original_aspect_ratio=decrease:force_divisible_by=2",
             "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
             "-profile:v", "baseline", "-level:v", "3.1", "-pix_fmt", "yuv420p",
             "-threads", "2", "-r", str(fps), "-g", str(fps), "-keyint_min", str(fps),
             "-sc_threshold", "0", "-b:v", "1000k", "-maxrate", "1500k", "-bufsize", "3000k"]
    if audio:
        args += ["-map", "1:a:0", "-c:a", "aac", "-profile:a", "aac_low",
                 "-ar", "48000", "-ac", "1", "-b:a", "64k"]
    else:
        args += ["-an"]
    return args


class LiveStreams:
    """One high-quality player per camera, at most two on the host."""
    def __init__(self):
        self.lock = threading.Lock()
        self.active = set()

    def response(self, camera, status, audio, headers):
        if not status.get("ready"):
            raise ValueError("Waiting for the camera stream")
        args = input_args(camera, status, audio) + [
            "-movflags", "+frag_keyframe+empty_moov+default_base_moof",
            "-frag_duration", "1000000", "-f", "mp4", "pipe:1"]
        cid = camera.cfg.id
        # Reserve within the generator; the caller can never leak a slot if
        # an ASGI response is abandoned before the body is first consumed.
        async def generate():
            with self.lock:
                if cid in self.active or len(self.active) >= 2:
                    return
                self.active.add(cid)
            proc = None
            try:
                proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE,
                                                            stderr=asyncio.subprocess.DEVNULL)
                while True:
                    data = await asyncio.wait_for(proc.stdout.read(65536), timeout=20)
                    if not data:
                        break
                    yield data
            except (OSError, TimeoutError):
                return
            finally:
                # Cancellation from a disconnected browser must still terminate
                # FFmpeg; the subprocess may already have closed its pipe.
                if proc is not None and proc.returncode is None:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                    try:
                        await asyncio.shield(proc.communicate())
                    except asyncio.CancelledError:
                        pass
                with self.lock:
                    self.active.discard(cid)
        with self.lock:
            if cid in self.active or len(self.active) >= 2:
                raise RuntimeError("Full-quality player limit reached; close another player")
        return StreamingResponse(generate(), media_type="video/mp4",
                                 headers=headers | {"X-Accel-Buffering": "no",
                                                    "X-Momcozy-Codec": "avc1.42C01F" + (",mp4a.40.2" if audio else "")})
