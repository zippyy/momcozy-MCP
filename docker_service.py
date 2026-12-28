"""Headless BM04 supervisor and authenticated MCP over streamable HTTP."""
from __future__ import annotations

import argparse
import collections
import dataclasses
import datetime as dt
import hmac
import ipaddress
import json
import logging
import os
from pathlib import Path
import re
import socket
import subprocess
import sqlite3
import threading
import time
import urllib.request
from urllib.parse import urlsplit

from mcp.server.fastmcp import FastMCP, Image
from mcp.server.transport_security import TransportSecuritySettings
from starlette.concurrency import run_in_threadpool
from starlette.responses import FileResponse, JSONResponse, Response
import uvicorn
import camera_events as ce
from llm_inference import LLMService, LLMError, parse_settings as llm_settings
from person_detection import Detector, FrameCache, RecentTracks, Regions, DEFAULT_MODEL, validate_region
from vpn_access import vpn_hosts, route_check
from vpn_panel import VPNPanel
from camera_streams import LiveStreams
from camera_mobile import MobileStreams
from camera_recordings import Recordings
from camera_telemetry import Telemetry, CloudError
from camera_inventory import Inventory
from camera_media import (Timelapses, Discovery, private_dir, private_json,
                          private_ipv4, validate_credentials, MAX_CAMERAS)

LOG = logging.getLogger("momcozy")
CONFIG = Path("/config")
DATA = Path("/data")
BRIDGE = "/usr/local/bin/bm04-lan"
WARNING = "General person detection; not validated for infants, sleep safety, breathing or medical decisions."
ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,39}\Z")
TOKEN = re.compile(rb"[A-Za-z0-9_-]{32,256}\Z")
RFC1918 = tuple(ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def private_file(root: Path, name: str) -> Path:
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", name):
        raise ValueError("Private files must be simple filenames in /config")
    path = root / name
    if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077:
        raise ValueError("Private file missing or not mode 600")
    return path


@dataclasses.dataclass(frozen=True)
class Camera:
    id: str
    ip: str
    credentials: Path
    codec: str
    interval: int
    port: int
    motion: bool = False
    cry: bool = False
    managed: bool = False
    label: str = ""


def camera_from_entry(c, path, keys, index, managed=False):
    name = c["id"]
    addr = private_ipv4(c["ip"])
    if not isinstance(name, str) or not ID.fullmatch(name):
        raise ValueError("Invalid camera alias")
    validate_credentials(keys)
    codec = c.get("codec", "hevc")
    interval = c.get("detection_interval", 0)
    if codec not in ("hevc", "h264") or type(interval) is not int or not 0 <= interval <= 3600:
        raise ValueError("Invalid codec or detection interval (0 or 1–3600 seconds)")
    port = c.get("bridge_port", 8765 + index)
    if type(port) is not int or not 1024 <= port <= 65535:
        raise ValueError("Invalid bridge port")
    motion, cry = c.get("motion", False), c.get("cry", False)
    if type(motion) is not bool or type(cry) is not bool:
        raise ValueError("Feature flags must be booleans")
    return Camera(name, addr, path, codec, interval, port, motion, cry, managed)


def check_distinct(cameras, camera, keys):
    if len(cameras) >= MAX_CAMERAS:
        raise ValueError("Maximum eight cameras")
    for other in cameras:
        if camera.id == other.id or camera.ip == other.ip or camera.port == other.port:
            raise ValueError("Camera alias, address and bridge port must be unique")
        if json.loads(other.credentials.read_text())["device_id"] == keys["device_id"]:
            raise ValueError("Duplicate camera credentials")


def read_config(root=CONFIG, enrolled_root=None):
    raw = json.loads(private_file(root, "cameras.json").read_text())
    cs = raw["cameras"]
    if not isinstance(cs, list) or len(cs) > MAX_CAMERAS:
        raise ValueError("Configure up to eight cameras")
    cameras = []
    for i, c in enumerate(cs):
        path = private_file(root, c["credentials"])
        keys = json.loads(path.read_text())
        camera = camera_from_entry(c, path, keys, i)
        check_distinct(cameras, camera, keys)
        cameras.append(camera)
    if enrolled_root is not None:
        enrolled_root = private_dir(enrolled_root)
        for path in sorted(enrolled_root.glob("*.json")):
            path = private_file(enrolled_root, path.name)
            keys = json.loads(path.read_text())
            entry = keys["camera"]
            if entry.get("id") + ".json" != path.name or "bridge_port" not in entry:
                raise ValueError("Invalid enrolled camera record")
            camera = camera_from_entry(entry, path, keys, len(cameras), managed=True)
            check_distinct(cameras, camera, keys)
            cameras.append(camera)
    return cameras


class Enrollment:
    """Import an owner's existing credential JSON; never return or log secrets."""
    def __init__(self, root, cameras, port, launch, inventory=None):
        self.root = private_dir(root)
        self.cameras = cameras
        self.port = port
        self.launch = launch
        self.discovery = Discovery()
        self.inventory = inventory

    def add(self, raw):
        if not isinstance(raw, dict) or set(raw) != {
            "id", "ip", "codec", "detection_interval", "motion", "cry", "credentials", "route"
        }:
            raise ValueError("Incomplete camera enrollment request")
        name = raw["id"]
        if not isinstance(name, str) or not ID.fullmatch(name):
            raise ValueError("Camera alias must be 1–40 letters, digits, underscores or dashes")
        keys = validate_credentials(raw["credentials"])
        configs = self.inventory.all_configs() if self.inventory else [c.cfg for c in self.cameras.values()]
        if len(configs) >= MAX_CAMERAS:
            raise ValueError("Maximum eight cameras")
        used = {c.port for c in configs} | {self.port}
        port = None
        for candidate in range(8765, 8865):
            if candidate in used:
                continue
            try:
                check_bridge_port(candidate)
                port = candidate
                break
            except OSError:
                continue
        if port is None:
            raise RuntimeError("No available bridge port")
        path = self.root / (name + ".json")
        if path.exists() or path.is_symlink():
            raise ValueError("Camera alias already exists")
        entry = {k: raw[k] for k in ("id", "ip", "codec", "detection_interval", "motion", "cry")}
        entry["bridge_port"] = port
        camera = camera_from_entry(entry, path, keys, len(configs), managed=True)
        check_distinct(configs, camera, keys)
        if self.inventory and any(c.cfg.ip == camera.ip for c in self.cameras.values()):
            raise ValueError("Duplicate camera address")
        private_json(path, keys | {"camera": entry})
        # Keep a durable record even if the host is temporarily unable to start the bridge.
        # Startup will retry it on the next service restart.
        if self.inventory: self.inventory.register(camera)
        self.launch(camera)
        return {"camera_id": camera.id, "ip": camera.ip, "bridge_port": camera.port}

def check_bridge_port(port):
    """Match Go's TCP listener reuse behavior while rejecting a live listener."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        # Go net.Listen uses SO_REUSEADDR on Linux. Without it, recently closed
        # HTTP streaming connections can block our preflight during TIME_WAIT.
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", port))
        sock.listen(1)


def read_token(root=CONFIG):
    token = private_file(root, "api-token").read_bytes().strip()
    if not TOKEN.fullmatch(token):
        raise ValueError("Use a randomly generated URL-safe token with at least 32 characters")
    return token


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def request_local(url):
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}), NoRedirect()
    ).open(url, timeout=3)


def fresh(st, max_age=15):
    try:
        stamp = dt.datetime.fromisoformat(st["last_video"].replace("Z", "+00:00"))
        age = (dt.datetime.now(dt.timezone.utc) - stamp).total_seconds()
        return bool(st["connected"] and int(st["keyframes"]) > 0 and -5 <= age <= max_age)
    except (TypeError, ValueError, KeyError, AttributeError):
        return False


def fresh_audio(st, max_age=10):
    try:
        stamp = dt.datetime.fromisoformat(st["last_audio"].replace("Z", "+00:00"))
        age = (dt.datetime.now(dt.timezone.utc) - stamp).total_seconds()
        return bool(st["connected"] and st["audio_units"] > 0 and
                    st["audio_sample_rate"] > 0 and st["audio_channels"] > 0 and -5 <= age <= max_age)
    except (TypeError, ValueError, KeyError, AttributeError):
        return False


class History:
    """Bounded metadata-only history, no images or audio."""
    def __init__(self, path):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.lock = threading.Lock()
        with self.db:
            self.db.execute("""CREATE TABLE IF NOT EXISTS detections (
                seq INTEGER PRIMARY KEY, camera_id TEXT NOT NULL, metadata TEXT NOT NULL
            )""")
            self.db.execute("CREATE INDEX IF NOT EXISTS by_camera ON detections (camera_id, seq)")

    def append(self, camera_id, result):
        with self.lock, self.db:
            self.db.execute("INSERT INTO detections (camera_id, metadata) VALUES (?, ?)",
                            (camera_id, json.dumps(result)))
            self.db.execute("""DELETE FROM detections WHERE camera_id = ? AND seq NOT IN
                (SELECT seq FROM detections WHERE camera_id = ? ORDER BY seq DESC LIMIT 500)""",
                            (camera_id, camera_id))

    def recent(self, camera_id, limit):
        with self.lock:
            rows = self.db.execute(
                "SELECT metadata FROM detections WHERE camera_id = ? ORDER BY seq DESC LIMIT ?",
                (camera_id, limit)).fetchall()
        return [json.loads(row[0]) for row in rows]


class BridgeWatchdog:
    """Monotonic, per-process recovery policy independent of SDK reconnects."""
    STARTUP_TIMEOUT = 90
    OUTAGE_TIMEOUT = 60
    KEYFRAME_TIMEOUT = 90
    POLL_INTERVAL = 5

    def __init__(self, started):
        self.started = started
        self.last_ready = None
        self.last_keyframes = None
        self.last_keyframe_progress = started

    def observe(self, status, at):
        if not status.get("ready"):
            if self.last_ready is None:
                if at - self.started >= self.STARTUP_TIMEOUT:
                    return "no fresh stream after startup"
            elif at - self.last_ready >= self.OUTAGE_TIMEOUT:
                return "stream unavailable"
            return None
        self.last_ready = at
        count = status.get("keyframes")
        if count != self.last_keyframes:
            self.last_keyframes = count
            self.last_keyframe_progress = at
        elif at - self.last_keyframe_progress >= self.KEYFRAME_TIMEOUT:
            # Raw video fragments may continue even if no complete keyframe
            # is reconstructed. New viewers cannot join such a stream.
            return "no new keyframes"
        return None


class CameraRuntime:
    def __init__(self, cfg, database=None, activity=None, regions=None):
        self.activity = activity
        self.database = database
        self.cfg = cfg
        self.base = f"http://127.0.0.1:{cfg.port}"
        self.stop = threading.Event()
        self.restart = threading.Event()
        self.lock = threading.Lock()
        self.frame_lock = threading.Lock()
        self.detect_lock = threading.Lock()
        self.regions = regions
        self.tracks = RecentTracks()
        self.frame_cache = FrameCache(self)
        self.history = collections.deque(maxlen=500)
        self.proc = None
        self.thread = None
        self.detector_thread = None
        self.person_confidence = None
        self.watchdog_restarts = 0
        self.last_watchdog_reason = None

    def command(self):
        c = self.cfg
        return [BRIDGE, "--ip", c.ip, "--credentials", str(c.credentials),
                "--port", str(c.port), "--codec", c.codec]

    def request_restart(self):
        self.restart.set()

    def supervise(self):
        delay = 2
        while not self.stop.is_set():
            started = time.monotonic()
            try:
                # Do not expose upstream SDK errors or secret arguments to logs.
                self.proc = subprocess.Popen(self.command(), stdout=subprocess.DEVNULL,
                                             stderr=subprocess.DEVNULL)
                LOG.info("Bridge launched for %s", self.cfg.id)
                watchdog = BridgeWatchdog(started)
                next_check = started + watchdog.POLL_INTERVAL
                while not self.stop.wait(1) and self.proc.poll() is None:
                    if self.restart.is_set():
                        break
                    if time.monotonic() < next_check:
                        continue
                    status = self.status()
                    checked = time.monotonic()
                    next_check = checked + watchdog.POLL_INTERVAL
                    if self.stop.is_set() or self.restart.is_set():
                        break
                    reason = watchdog.observe(status, checked)
                    if reason:
                        with self.lock:
                            self.watchdog_restarts += 1
                            self.last_watchdog_reason = reason
                        LOG.warning("Bridge watchdog restarting %s: %s", self.cfg.id, reason)
                        break
            except OSError:
                LOG.error("Unable to launch bridge for %s", self.cfg.id)
            finally:
                if self.proc is not None:
                    if self.proc.poll() is None:
                        self.proc.terminate()
                        try:
                            self.proc.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            self.proc.kill()
                            self.proc.wait()
                    self.proc = None
                    self.frame_cache.clear()
            if self.restart.is_set():
                self.restart.clear()
                delay = 2
                continue
            if not self.stop.is_set():
                delay = 2 if time.monotonic() - started > 60 else min(delay * 2, 60)
                LOG.warning("Bridge exited for %s; retry in %ds", self.cfg.id, delay)
                # A route change wakes a bridge in reconnect backoff promptly.
                until = time.monotonic() + delay
                while not self.stop.wait(min(1, max(0, until-time.monotonic()))):
                    if self.restart.is_set() or time.monotonic() >= until:
                        self.restart.clear()
                        break

    def start(self, detector):
        self.thread = threading.Thread(target=self.supervise, daemon=True)
        self.thread.start()
        if self.cfg.interval and detector.available():
            self.frame_cache.ensure(persistent=True)
        if self.cfg.interval:
            self.detector_thread = threading.Thread(target=self.continuous, args=(detector,), daemon=True)
            self.detector_thread.start()

    def continuous(self, detector):
        delay = self.cfg.interval
        while not self.stop.wait(delay):
            started = time.monotonic()
            self.detect(detector)
            # Target start-to-start cadence, without overlapping expensive inferences.
            delay = max(1, self.cfg.interval - (time.monotonic() - started))

    def status(self):
        with self.lock:
            st = {"camera_id": self.cfg.id, "label": self.cfg.label or self.cfg.id,
                  "connected": False, "ready": False, "audio_ready": False, "state": "unavailable",
                  "watchdog_restarts": self.watchdog_restarts,
                  "last_watchdog_reason": self.last_watchdog_reason}
        try:
            proc = self.proc
            if proc is None or proc.poll() is not None:
                return st
            with request_local(self.base + "/status") as resp:
                raw = json.loads(resp.read(65536))
            for k in ("codec", "connected", "state", "width", "height", "fps",
                      "video_units", "raw_video_bytes", "decoded_nal_units", "keyframes", "last_video",
                      "audio_sample_rate", "audio_channels", "audio_units", "last_audio"):
                if k in raw:
                    st[k] = raw[k]
            st["ready"] = fresh(raw)
            st["audio_ready"] = fresh_audio(raw)
        except (OSError, ValueError, TypeError):
            pass
        return st

    def snapshot(self):
        with self.frame_lock:
            st = self.status()
            if not st["ready"]:
                raise RuntimeError("Camera has no fresh keyframe")
            cached = self.frame_cache.latest()
            if cached is not None:
                return cached
            fps = st.get("fps", 25)
            if type(fps) is not int or not 1 <= fps <= 120:
                fps = 25
            cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
                   "-xerror", "-err_detect", "explode", "-rw_timeout", "10000000",
                   "-f", self.cfg.codec, "-framerate", str(fps),
                   "-i", self.base + "/video." + self.cfg.codec,
                   "-an", "-frames:v", "1", "-vf", "scale='min(1280,iw)':-2",
                   "-c:v", "mjpeg", "-q:v", "4", "-f", "image2pipe", "pipe:1"]
            try:
                out = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     timeout=18, check=True).stdout
            except (OSError, subprocess.SubprocessError):
                raise RuntimeError("Unable to decode a fresh camera frame") from None
            if not out.startswith(b"\xff\xd8") or not out.endswith(b"\xff\xd9") or len(out) > 4_000_000:
                raise RuntimeError("No valid snapshot received")
            return out

    def detect(self, detector):
        with self.detect_lock:
            return self._detect(detector)

    def _detect(self, detector):
        result = {"camera_id": self.cfg.id, "timestamp": now(), "warning": WARNING}
        try:
            if not detector.available():
                raise RuntimeError("Local person model not installed")
            region = self.regions.get(self.cfg.id) if self.regions is not None else None
            jpg = self.snapshot()
            captured = time.monotonic()
            inference = detector.infer(jpg, region, confidence=self.person_confidence) if self.person_confidence is not None else detector.infer(jpg, region)
            del jpg
            if time.monotonic() - captured > 30 or not self.status()["ready"]:
                raise RuntimeError("Detection result is no longer fresh")
            result.update(inference)
            result["recent_tracks"] = self.tracks.observe(result["detections"])
            result["region"] = region
        except Exception:
            result["error"] = "Local detector unavailable or no decodable fresh frame"
        with self.lock:
            self.history.append(result)
        if self.database is not None:
            try:
                self.database.append(self.cfg.id, result)
            except sqlite3.Error:
                LOG.warning("Metadata history write failed for %s", self.cfg.id)
        if self.activity is not None:
            if "error" in result:
                self.activity.update(self.cfg.id, "person", None, status="inference_unavailable")
            else:
                scores = [v["confidence"] for v in result["detections"]]
                self.activity.update(self.cfg.id, "person", bool(result["person_count"]),
                                     max(scores) if scores else 0.0,
                                     metrics={"threshold": detector.confidence})
        return result

    def recent(self, limit=20):
        if self.database is not None:
            try:
                return self.database.recent(self.cfg.id, limit)
            except sqlite3.Error:
                LOG.warning("Metadata history read failed for %s", self.cfg.id)
        with self.lock:
            return list(self.history)[-limit:][::-1]


DASHBOARD = Path(__file__).resolve().parent / "dashboard"
DASHBOARD_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; "
        "connect-src 'self'; manifest-src 'self'; img-src 'self' blob:; media-src 'self' blob:; base-uri 'none'; frame-ancestors 'none'; form-action 'none'",
}
DASHBOARD_FILES = {
    "/": ("index.html", "text/html"),
    "/dashboard.css": ("dashboard.css", "text/css"),
    "/dashboard.js": ("dashboard.js", "text/javascript"),
    "/platform.js": ("platform.js", "text/javascript"),
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
    "/app-icon.png": ("app-icon.png", "image/png"),
    "/app-icon-large.png": ("app-icon-large.png", "image/png"),
}


class BearerApp:
    def __init__(self, inner, token, cameras, detector, port, allowed_hosts, activity=None, regions=None, llm=None, vpn=None, enrollment=None, timelapses=None, recordings=None, telemetry=None, inventory=None):
        self.llm = llm
        self.vpn = vpn
        self.enrollment = enrollment
        self.timelapses = timelapses
        self.recordings, self.telemetry, self.inventory = recordings, telemetry, inventory
        self.live_streams = LiveStreams()
        self.mobile_streams = MobileStreams(self.live_streams)
        self.inner = inner
        self.token = token
        self.cameras = cameras
        self.detector = detector
        self.activity = activity
        self.regions = regions
        self.allowed_hosts = {"127.0.0.1", "localhost", f"127.0.0.1:{port}", f"localhost:{port}"}
        self.allowed_hosts.update(host.lower() for host in allowed_hosts)

    def dashboard_host_allowed(self, scope):
        hosts = [v.decode("latin1").lower() for k, v in scope["headers"] if k.lower() == b"host"]
        if len(hosts) != 1 or hosts[0] not in self.allowed_hosts:
            return False
        origins = [v.decode("latin1") for k, v in scope["headers"] if k.lower() == b"origin"]
        if origins:
            if len(origins) != 1:
                return False
            try:
                origin = urlsplit(origins[0])
                if (origin.scheme not in ("http", "https") or origin.netloc.lower() != hosts[0]
                        or origin.path or origin.query or origin.fragment):
                    return False
            except ValueError:
                return False
        return True

    def authorized(self, scope):
        values = [v for k, v in scope["headers"] if k.lower() == b"authorization"]
        if len(values) != 1:
            return False
        scheme, _, value = values[0].partition(b" ")
        return scheme.lower() == b"bearer" and hmac.compare_digest(value, self.token)

    async def vpn_api(self, scope, path, method, receive):
        def reply(data, code=200):
            return JSONResponse(data, status_code=code, headers=DASHBOARD_HEADERS)
        if self.vpn is None:
            return reply({"error": "VPN panel unavailable"}, 503)
        admin = self.vpn.admin(scope)
        if path == "/api/vpn" and method == "GET":
            return reply(await self.vpn.status(admin))
        if path not in ("/api/vpn/action", "/api/vpn/access", "/api/vpn/route", "/api/vpn/camera-route") or method != "POST":
            return reply({"error": "Unknown VPN action"}, 404)
        if path != "/api/vpn/route" and not admin:
            return reply({"error": "VPN admin token required"}, 403)
        try:
            body = bytearray()
            while True:
                message = await receive()
                if message["type"] != "http.request":
                    raise ValueError("Request interrupted")
                body.extend(message.get("body", b""))
                if len(body) > 2048:
                    return reply({"error": "Request too large"}, 413)
                if not message.get("more_body"):
                    break
            raw = json.loads(body)
            if not isinstance(raw, dict):
                raise ValueError("Invalid request")
            if path == "/api/vpn/route":
                cid = raw.get("camera_id")
                if set(raw) != {"camera_id"} or not isinstance(cid, str) or cid not in self.cameras:
                    raise ValueError("Select a configured camera")
                return reply(await run_in_threadpool(route_check, self.cameras[cid].cfg.ip))
            if path == "/api/vpn/camera-route":
                if set(raw) != {"camera_id", "mode"}:
                    raise ValueError("Invalid routing preference")
                await self.vpn.camera_routes.save(raw["camera_id"], raw["mode"])
                return reply(self.vpn.camera_routes.info())
            if path == "/api/vpn/access":
                if set(raw) != {"addresses"}:
                    raise ValueError("Invalid request")
                await self.vpn.save(raw["addresses"])
                return reply({"saved": True})
            provider = raw.pop("provider", None)
            if not isinstance(provider, str) or provider not in ("tailscale", "zerotier"):
                raise ValueError("Unknown VPN provider")
            if raw.get("action") not in ("connect", "disconnect", "join", "leave", "routes"):
                raise ValueError("Invalid VPN action")
            return reply(await self.vpn.request(provider, raw))
        except (ValueError, UnicodeError):
            return reply({"error": "Invalid VPN request or address; check settings"}, 400)
        except (RuntimeError, OSError):
            return reply({"error": "VPN command or persistence failed; check the managed client"}, 503)

    async def management_api(self, scope, path, method, receive):
        def reply(data, code=200):
            return JSONResponse(data, status_code=code, headers=DASHBOARD_HEADERS)
        admin = bool(self.vpn and self.vpn.admin(scope))
        if path == "/api/management" and method == "GET":
            return reply({"admin": admin, "admin_available": bool(self.vpn and self.vpn.admin_token),
                          "enrollment": self.enrollment is not None,
                          "timelapses": self.timelapses is not None,
                          "camera_count": len(self.cameras), "camera_limit": MAX_CAMERAS})
        if path.startswith("/api/enrollment/"):
            if not admin:
                return reply({"error": "Admin token required"}, 403)
            if self.enrollment is None:
                return reply({"error": "Enrollment unavailable"}, 503)
            if method != "POST":
                return reply({"error": "Method not allowed"}, 405)
            try:
                raw = await self.read_body(receive, 16384)
                if path == "/api/enrollment/test" and set(raw) == {"ip"}:
                    return reply(await run_in_threadpool(route_check, private_ipv4(raw["ip"])))
                if path == "/api/enrollment/discover" and set(raw) == {"subnet"}:
                    return reply({"candidates": await run_in_threadpool(self.enrollment.discovery.scan, raw["subnet"])})
                if path == "/api/enrollment/add":
                    mode = raw.get("route")
                    if mode not in ("auto", "lan", "tailscale", "zerotier"):
                        raise ValueError("Choose a valid camera network")
                    if mode != "auto" and not self.vpn.camera_routes.available:
                        return reply({"error": "Camera routing service unavailable; choose Auto or start camera-routing"}, 503)
                    result = self.enrollment.add(raw)
                    if mode != "auto":
                        try:
                            await self.vpn.camera_routes.save(result["camera_id"], mode)
                        except (OSError, RuntimeError, ValueError):
                            result["warning"] = "Camera added; route preference not saved. Set it in Network & VPN."
                    return reply(result, 201)
                return reply({"error": "Unknown enrollment action"}, 404)
            except ValueError as exc:
                # Only our validation messages are returned; JSON/IP exceptions can contain input.
                message = str(exc)
                if not message.startswith(("Enter a private", "Invalid camera", "Incomplete camera",
                        "Camera alias", "Import a camera", "Credentials require", "Local key",
                        "Maximum eight", "Camera alias, address", "Duplicate camera", "Invalid codec",
                        "Invalid bridge", "Feature flags", "Choose a valid")):
                    message = "Invalid enrollment request"
                return reply({"error": message}, 400)
            except (OSError, RuntimeError, KeyError, TypeError):
                return reply({"error": "Enrollment or discovery unavailable; check data permissions and routing"}, 503)
        match = re.fullmatch(r"/api/cameras/([a-zA-Z0-9][a-zA-Z0-9_-]{0,39})/timelapses(?:/([0-9a-f]{24})(?:/(video|finish))?)?", path)
        if not match or match[1] not in self.cameras:
            return reply({"error": "Unknown camera or endpoint"}, 404)
        if not self.timelapses:
            return reply({"error": "Timelapses unavailable"}, 503)
        cid, rid, action = match.groups()
        try:
            if method == "GET" and rid is None:
                return reply(await run_in_threadpool(self.timelapses.list, cid))
            if method == "GET" and rid and action == "video":
                video = await run_in_threadpool(self.timelapses.video, cid, rid)
                return FileResponse(video, media_type="video/mp4", headers=DASHBOARD_HEADERS)
            if not admin:
                return reply({"error": "Admin token required"}, 403)
            if method == "POST" and rid is None:
                raw = await self.read_body(receive, 1024)
                return reply(await run_in_threadpool(self.timelapses.start, cid, raw), 201)
            if method == "POST" and rid and action == "finish":
                return reply(await run_in_threadpool(self.timelapses.finish, cid, rid))
            if method == "DELETE" and rid and action is None:
                await run_in_threadpool(self.timelapses.delete, cid, rid)
                return reply({"deleted": True})
            return reply({"error": "Method not allowed"}, 405)
        except ValueError as exc:
            # Validation errors in Timelapses are fixed strings; don't echo malformed JSON.
            if isinstance(exc, (json.JSONDecodeError, UnicodeError)):
                return reply({"error": "Invalid recording request"}, 400)
            return reply({"error": str(exc)}, 400)
        except (OSError, RuntimeError, TypeError):
            return reply({"error": "Recording unavailable; check local storage"}, 503)

    @staticmethod
    async def read_body(receive, limit):
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] != "http.request":
                raise ValueError("Request interrupted")
            body.extend(message.get("body", b""))
            if len(body) > limit:
                raise ValueError("Request too large")
            if not message.get("more_body"):
                break
        value = json.loads(body)
        if not isinstance(value, dict):
            raise ValueError("Invalid request")
        return value

    async def platform_api(self, scope, path, method, receive):
        def reply(data, code=200):
            return JSONResponse(data, status_code=code, headers=DASHBOARD_HEADERS)
        admin = bool(self.vpn and self.vpn.admin(scope))
        if method != "GET" and not admin:
            return reply({"error": "Admin token required"}, 403)
        try:
            if path == "/api/platform":
                if method != "GET":
                    return reply({"error": "Method not allowed"}, 405)
                import shutil
                disk = shutil.disk_usage(DATA)
                return reply({"recordings": self.recordings is not None, "telemetry": self.telemetry is not None,
                              "admin": admin, "disk_free_bytes": disk.free, "disk_total_bytes": disk.total,
                              "cpu_load": list(os.getloadavg()) if hasattr(os, "getloadavg") else None,
                              "camera_count": len(self.cameras)})
            if path == "/api/platform/inventory" and method == "GET":
                if not admin or not self.inventory:
                    return reply({"error":"Administrator access required"},403)
                return reply(self.inventory.info())
            m = re.fullmatch(r"/api/platform/inventory/([a-zA-Z0-9][a-zA-Z0-9_-]{0,39})",path)
            if m and method == "PUT" and self.inventory:
                raw = await self.read_body(receive,4096)
                return reply(await run_in_threadpool(self.inventory.save,m[1],raw))
            m = re.fullmatch(r"/api/platform/cameras/([a-zA-Z0-9][a-zA-Z0-9_-]{0,39})/(live-stream|live-stream-audio|telemetry|temperature-history|control|recordings|reconnect)(?:/([0-9a-f]{24})(?:/(video))?)?",path)
            if not m or m[1] not in self.cameras:
                return reply({"error":"Unknown camera or endpoint"},404)
            cid, action, rid, play = m.groups()
            cam = self.cameras[cid]
            if action != "recordings" and rid:
                return reply({"error":"Unknown endpoint"},404)
            if action in ("live-stream","live-stream-audio") and method == "GET":
                status = await run_in_threadpool(cam.status)
                return self.live_streams.response(cam,status,action.endswith("-audio"),DASHBOARD_HEADERS)
            if action == "reconnect" and method == "POST":
                raw = await self.read_body(receive, 128)
                if raw:
                    raise ValueError("Unexpected reconnect options")
                cam.request_restart()
                LOG.info("Manual bridge reconnect requested for %s", cid)
                return reply({"camera_id": cid, "reconnect_requested": True}, 202)
            if action == "telemetry" and method == "GET":
                return reply(self.telemetry.info(cid) if self.telemetry else {"configured":False,"temperature":None,"ptz":[],"night_vision":[],"error":"Telemetry unavailable"})
            if action == "temperature-history" and method == "GET":
                return reply(await run_in_threadpool(self.telemetry.history,cid) if self.telemetry else [])
            if action == "control" and method == "POST":
                if not self.telemetry:return reply({"error":"Telemetry unavailable"},503)
                raw = await self.read_body(receive,1024)
                if set(raw) != {"action","value"}:raise ValueError("Invalid camera command")
                return reply(await run_in_threadpool(self.telemetry.control,cid,raw["action"],raw["value"]))
            if action == "recordings":
                if not self.recordings:return reply({"error":"Recording storage unavailable"},503)
                if method == "GET" and not rid:
                    return reply(await run_in_threadpool(self.recordings.info,cid))
                if method == "GET" and rid and play:
                    file = await run_in_threadpool(self.recordings.video,cid,rid)
                    return FileResponse(file,media_type="video/mp4",headers=DASHBOARD_HEADERS)
                if method == "PUT" and not rid:
                    raw=await self.read_body(receive,4096)
                    return reply(await run_in_threadpool(self.recordings.save,cid,raw))
                if method == "DELETE" and rid and not play:
                    await run_in_threadpool(self.recordings.delete,cid,rid)
                    return reply({"deleted":True})
            return reply({"error":"Method not allowed"},405)
        except CloudError as exc:
            return reply({"error":str(exc)},503)
        except (ValueError,TypeError,KeyError):
            return reply({"error":"Invalid or unavailable option; review camera capabilities and settings"},400)
        except (RuntimeError,OSError,sqlite3.Error):
            return reply({"error":"Service temporarily unavailable; check stream, limits and local storage"},503)

    async def mobile_api(self, path, method, receive):
        def reply(data, code=200):
            return JSONResponse(data, status_code=code, headers=DASHBOARD_HEADERS)
        m = re.fullmatch(r"/api/mobile/live/([a-zA-Z0-9][a-zA-Z0-9_-]{0,39})", path)
        if m and method == "POST" and m[1] in self.cameras:
            try:
                raw = await self.read_body(receive, 256)
                if set(raw) != {"audio"} or type(raw["audio"]) is not bool:
                    raise ValueError()
                return reply(await run_in_threadpool(self.mobile_streams.create, self.cameras[m[1]], raw["audio"]), 201)
            except (ValueError, TypeError):
                return reply({"error":"Camera or requested audio is not ready"}, 503)
            except (RuntimeError, OSError):
                return reply({"error":"Live player unavailable; close other full-quality players"}, 503)
        m = re.fullmatch(r"/api/mobile/live/([0-9a-f]{64})", path)
        if m and method == "DELETE":
            await run_in_threadpool(self.mobile_streams.cancel, m[1])
            return reply({"closed":True})
        return reply({"error":"Unknown mobile endpoint"},404)

    async def dashboard_api(self, path, method, receive):
        if path == "/api/cameras" and method == "GET":
            statuses = await run_in_threadpool(lambda: [c.status() for c in list(self.cameras.values())])
            return JSONResponse(statuses, headers=DASHBOARD_HEADERS)
        match = re.fullmatch(r"/api/cameras/([a-zA-Z0-9][a-zA-Z0-9_-]{0,39})/(snapshot|detections|detect|activity|events|region|llm|live-frame)", path)
        if not match or match[1] not in self.cameras:
            return JSONResponse({"error": "Unknown camera or endpoint"}, status_code=404, headers=DASHBOARD_HEADERS)
        camera = self.cameras[match[1]]
        action = match[2]
        if action == "llm":
            if method == "GET":
                return JSONResponse(self.llm.info(match[1]) if self.llm else
                                    {"enabled": False, "profiles": [], "latest": None}, headers=DASHBOARD_HEADERS)
            if method != "POST":
                return JSONResponse({"error": "Method not allowed"}, status_code=405, headers=DASHBOARD_HEADERS)
            if self.llm is None:
                return JSONResponse({"error": "LLM not configured"}, status_code=403, headers=DASHBOARD_HEADERS)
            try:
                body = bytearray()
                while True:
                    message = await receive()
                    if message["type"] != "http.request":
                        raise ValueError("Request interrupted")
                    body.extend(message.get("body", b""))
                    if len(body) > 1024:
                        return JSONResponse({"error": "Request too large"}, status_code=413, headers=DASHBOARD_HEADERS)
                    if not message.get("more_body"):
                        break
                raw = json.loads(body)
                if not isinstance(raw, dict) or set(raw) - {"profile", "mode", "confirm_image"}:
                    raise ValueError("Invalid request")
                result = await run_in_threadpool(self.llm.analyze, match[1], raw.get("profile"),
                                                 raw.get("mode", "metadata"), raw.get("confirm_image", False))
                return JSONResponse(result, headers=DASHBOARD_HEADERS)
            except LLMError as exc:
                return JSONResponse({"error": str(exc)}, status_code=400, headers=DASHBOARD_HEADERS)
            except (ValueError, UnicodeError):
                return JSONResponse({"error": "Invalid analysis request"}, status_code=400, headers=DASHBOARD_HEADERS)
        if action == "region":
            if self.regions is None:
                return JSONResponse({"error": "Region editing unavailable"}, status_code=503, headers=DASHBOARD_HEADERS)
            if method == "GET":
                return JSONResponse({"region": self.regions.get(match[1])}, headers=DASHBOARD_HEADERS)
            if method != "PUT":
                return JSONResponse({"error": "Method not allowed"}, status_code=405, headers=DASHBOARD_HEADERS)
            try:
                body = bytearray()
                while True:
                    message = await receive()
                    if message["type"] != "http.request":
                        raise ValueError("Request interrupted")
                    body.extend(message.get("body", b""))
                    if len(body) > 1024:
                        return JSONResponse({"error": "Request too large"}, status_code=413, headers=DASHBOARD_HEADERS)
                    if not message.get("more_body"):
                        break
                raw = json.loads(body)
                if not isinstance(raw, dict) or set(raw) != {"region"}:
                    raise ValueError("Invalid payload")
                value = validate_region(raw["region"])
                value = await run_in_threadpool(self.regions.put, match[1], value)
                return JSONResponse({"region":value}, headers=DASHBOARD_HEADERS)
            except (ValueError, UnicodeError):
                return JSONResponse({"error":"Invalid region (minimum 8% per dimension)"}, status_code=400, headers=DASHBOARD_HEADERS)
            except OSError:
                return JSONResponse({"error":"Unable to save region"}, status_code=503, headers=DASHBOARD_HEADERS)
        if method != ("POST" if action == "detect" else "GET"):
            return JSONResponse({"error": "Method not allowed"}, status_code=405, headers=DASHBOARD_HEADERS)
        try:
            if action in ("events", "activity"):
                if self.activity is None:
                    return JSONResponse([], headers=DASHBOARD_HEADERS)
                fn = self.activity.current if action == "activity" else self.activity.recent
                result = await run_in_threadpool(fn, match[1])
                return JSONResponse(result, headers=DASHBOARD_HEADERS)
            if action == "live-frame":
                camera.frame_cache.ensure(live=True)
                jpg = camera.frame_cache.latest(max_age=2)
                if jpg is None:
                    return JSONResponse({"error": "Waiting for fresh live frames"}, status_code=503, headers=DASHBOARD_HEADERS)
                return Response(jpg, media_type="image/jpeg", headers=DASHBOARD_HEADERS)
            if action == "snapshot":
                jpg = await run_in_threadpool(camera.snapshot)
                return Response(jpg, media_type="image/jpeg", headers=DASHBOARD_HEADERS)
            if action == "detect":
                result = await run_in_threadpool(camera.detect, self.detector)
                return JSONResponse(result, headers=DASHBOARD_HEADERS)
            result = await run_in_threadpool(camera.recent, 50)
            return JSONResponse(result, headers=DASHBOARD_HEADERS)
        except Exception:
            return JSONResponse({"error": "Camera data unavailable"}, status_code=503, headers=DASHBOARD_HEADERS)

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            self.mobile_streams.start()
            if self.vpn:
                self.vpn.start()
            try:
                return await self.inner(scope, receive, send)
            finally:
                await run_in_threadpool(self.mobile_streams.close)
                if self.vpn:
                    await self.vpn.stop()
        if scope["type"] != "http":
            await send({"type": "websocket.close", "code": 1008})
            return
        path, method = scope["path"], scope["method"]
        dashboard = path in DASHBOARD_FILES or path.startswith("/api/")
        if dashboard and not self.dashboard_host_allowed(scope):
            return await JSONResponse({"error": "Invalid dashboard host or origin"}, status_code=421,
                                      headers=DASHBOARD_HEADERS)(scope, receive, send)
        # The public shell contains no configured camera names, status or token.
        # All camera data and actions require the same bearer token as MCP.
        if path in DASHBOARD_FILES and method == "GET":
            filename, media_type = DASHBOARD_FILES[path]
            return await FileResponse(DASHBOARD / filename, media_type=media_type,
                                      headers=DASHBOARD_HEADERS)(scope, receive, send)
        # A playback ticket authorizes only its generated manifest/segments.
        # It cannot authorize the dashboard, camera controls or other APIs.
        hls = re.fullmatch(r"/api/mobile/hls/([0-9a-f]{64})/([^/]+)", path)
        if hls and method == "GET":
            result = await run_in_threadpool(self.mobile_streams.media, hls[1], hls[2], DASHBOARD_HEADERS)
            return await result(scope, receive, send)
        if not self.authorized(scope):
            return await JSONResponse({"error": "Unauthorized"}, status_code=401,
                                      headers={"WWW-Authenticate": "Bearer", "Cache-Control": "no-store"})(scope, receive, send)
        if path.startswith("/api/"):
            response = (await self.mobile_api(path, method, receive)
                        if path.startswith("/api/mobile/")
                        else await self.vpn_api(scope, path, method, receive)
                        if path == "/api/vpn" or path.startswith("/api/vpn/")
                        else await self.management_api(scope, path, method, receive)
                        if path == "/api/management" or path.startswith("/api/enrollment/") or "/timelapses" in path
                        else await self.platform_api(scope, path, method, receive)
                        if path == "/api/platform" or path.startswith("/api/platform/")
                        else await self.dashboard_api(path, method, receive))
            return await response(scope, receive, send)
        if path == "/healthz" and method == "GET":
            return await JSONResponse({"status": "ok"}, headers={"Cache-Control": "no-store"})(scope, receive, send)
        return await self.inner(scope, receive, send)


def make_app(cameras, detector, token, port, allowed_hosts, activity=None, regions=None, llm=None, vpn=None, enrollment=None, timelapses=None, recordings=None, telemetry=None, inventory=None):
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=["127.0.0.1:*", "localhost:*", *allowed_hosts],
        allowed_origins=[],
    )
    mcp = FastMCP("Momcozy BM04", stateless_http=True, json_response=True,
                  streamable_http_path="/mcp", port=port, transport_security=security)
    def get(camera_id):
        if camera_id not in cameras:
            raise ValueError("Unknown camera ID; use list_cameras")
        return cameras[camera_id]

    @mcp.tool()
    def list_cameras() -> list[dict]:
        """List configured camera aliases and current stream readiness."""
        return [c.status() for c in list(cameras.values())]

    @mcp.tool()
    def get_camera_status(camera_id: str) -> dict:
        """Read live stream status. A connected camera is not a safety assessment."""
        return get(camera_id).status()

    @mcp.tool()
    def get_snapshot(camera_id: str) -> Image:
        """Return one fresh JPEG only when requested. A remote MCP client may upload it."""
        return Image(data=get(camera_id).snapshot(), format="jpeg")

    @mcp.tool()
    def detect_person(camera_id: str) -> dict:
        """Run local CPU person detection; returns only metadata, not an infant-safety assessment."""
        return get(camera_id).detect(detector)

    @mcp.tool()
    def get_recent_detections(camera_id: str, limit: int = 20) -> list[dict]:
        """Recent local inference results, newest first. Errors are not empty detections."""
        if not 1 <= limit <= 500:
            raise ValueError("limit must be 1–500")
        return get(camera_id).recent(limit)

    @mcp.tool()
    def get_camera_activity(camera_id: str) -> list[dict]:
        """Current person, motion and cry-like audio metadata. Null active means unavailable or disabled."""
        get(camera_id)
        return activity.current(camera_id) if activity is not None else []

    @mcp.tool()
    def get_recent_events(camera_id: str, limit: int = 50) -> list[dict]:
        """Recent activity transitions; no footage or audio. Not an infant-safety assessment."""
        get(camera_id)
        if not 1 <= limit <= 1000:
            raise ValueError("limit must be 1–1000")
        return activity.recent(camera_id, limit) if activity is not None else []

    if llm is not None:
        @mcp.tool()
        def list_llm_profiles(camera_id: str) -> dict:
            """List configured BYOK inference profiles and modes for this camera."""
            get(camera_id)
            return llm.info(camera_id)

        @mcp.tool()
        def analyze_camera(camera_id: str, profile: str, mode: str = "metadata", confirm_image: bool = False) -> dict:
            """Run paid inference against a configured endpoint. Metadata leaves the server; vision sends a fresh image only with explicit user consent and confirm_image=true. Not a safety assessment."""
            get(camera_id)
            return llm.analyze(camera_id, profile, mode, confirm_image)

        @mcp.tool()
        def get_latest_llm_analysis(camera_id: str) -> dict:
            """Read the last supplemental AI observation without a provider request."""
            get(camera_id)
            return llm.info(camera_id)

    @mcp.tool()
    def get_camera_telemetry(camera_id: str) -> dict:
        """Reported temperature and available control capabilities; unavailable is not a safety result."""
        get(camera_id)
        return telemetry.info(camera_id) if telemetry else {"configured":False,"temperature":None}

    @mcp.tool()
    def get_temperature_history(camera_id: str, limit: int = 288) -> list[dict]:
        """Previously retrieved temperature sensor values, newest first."""
        get(camera_id)
        return telemetry.history(camera_id,limit) if telemetry else []

    @mcp.tool()
    def get_camera_recordings(camera_id: str) -> list[dict]:
        """List locally stored clip metadata only; does not upload recordings."""
        get(camera_id)
        return recordings.list(camera_id) if recordings else []

    app = BearerApp(mcp.streamable_http_app(), token, cameras, detector, port, allowed_hosts, activity, regions, llm, vpn, enrollment, timelapses, recordings, telemetry, inventory)
    if vpn:
        original_hosts = set(app.allowed_hosts)
        live_security = mcp.settings.transport_security
        original_security_hosts = list(live_security.allowed_hosts)
        def update_hosts(ips):
            extra = vpn_hosts(",".join(ips), port)
            app.allowed_hosts = original_hosts | set(extra)
            live_security.allowed_hosts = original_security_hosts + extra
        vpn.update_hosts = update_hosts
        update_hosts(vpn.desired)
    return app


def main():
    args = argparse.ArgumentParser()
    modes = args.add_mutually_exclusive_group()
    modes.add_argument("--healthcheck", action="store_true")
    modes.add_argument("--check-routes", action="store_true", help="Probe each configured camera TCP signalling path; no camera login")
    modes.add_argument("--reconnect-camera", metavar="CAMERA_ID",
                       help="Request an authenticated restart of one camera bridge")
    args = args.parse_args()
    port = int(os.getenv("MOMCOZY_PORT", "8080"))
    if not 1024 <= port <= 65535 or 8765 <= port <= 8772:
        raise SystemExit("Choose an MCP port outside 8765–8772, at least 1024")
    try:
        token = read_token()
        if args.reconnect_camera:
            if not ID.fullmatch(args.reconnect_camera):
                raise SystemExit("Invalid camera ID")
            try:
                admin = private_file(DATA, "vpn-admin-token").read_text().strip()
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/platform/cameras/{args.reconnect_camera}/reconnect",
                    data=b"{}", method="POST", headers={
                        "Authorization": "Bearer " + token.decode(),
                        "X-Momcozy-VPN-Admin": admin,
                        "Content-Type": "application/json"})
                with urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect()).open(req, timeout=5) as resp:
                    result = json.loads(resp.read(1024))
                    if resp.status != 202 or result != {"camera_id": args.reconnect_camera, "reconnect_requested": True}:
                        raise RuntimeError()
                print(f"Reconnect requested for {args.reconnect_camera}")
                return 0
            except (OSError, ValueError, RuntimeError):
                raise SystemExit("Reconnect request failed; check camera ID, service and private admin token") from None
        if args.healthcheck:
            req = urllib.request.Request(f"http://127.0.0.1:{port}/healthz",
                                         headers={"Authorization": "Bearer " + token.decode()})
            with urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect()).open(req, timeout=3) as resp:
                return 0 if resp.status == 200 else 1
        configs = read_config(enrolled_root=DATA / "enrolled-cameras")
        path = CONFIG / "features.json"
        raw_features = json.loads(private_file(CONFIG, "features.json").read_text()) if path.exists() or path.is_symlink() else {}
        flags, thresholds, mqtt_config, push_config = ce.settings(
            raw_features, [c.id for c in configs],
            lambda name: private_file(CONFIG, name).read_text().strip())
        for c in configs:
            if c.managed and c.id not in raw_features.get("cameras", {}):
                flags[c.id] = {"motion": c.motion, "cry": c.cry}
        inventory = Inventory(DATA / "camera-overrides.json",configs,flags,thresholds)
        configs = inventory.configs()
        for c in configs:
            flags[c.id] = {"motion":c.motion,"cry":c.cry}
        if args.check_routes:
            results = [{"camera_id": c.id, **route_check(c.ip)} for c in configs]
            print(json.dumps(results, indent=2))
            return 0 if all(r["tcp_6668"] and r.get("tcp_source_matches_udp") for r in results) else 1
    except Exception:
        if args.healthcheck:
            return 1
        raise SystemExit("Invalid or unreadable private configuration. See README.") from None

    bind = os.getenv("MOMCOZY_BIND", "127.0.0.1")
    if bind not in ("127.0.0.1", "0.0.0.0"):
        raise SystemExit("MOMCOZY_BIND must be 127.0.0.1 or 0.0.0.0")
    hosts = [v.strip() for v in os.getenv("MOMCOZY_ALLOWED_HOSTS", "").split(",") if v.strip()]
    try:
        # Only explicit VPN IPs, never a broad DNS-rebinding exception.
        overlay_hosts = vpn_hosts(os.getenv("MOMCOZY_VPN_IPS", ""), port)
        if overlay_hosts and bind != "127.0.0.1":
            LOG.warning("VPN dashboard relay requires MOMCOZY_BIND=127.0.0.1; automatic VPN hosts disabled")
        else:
            hosts.extend(overlay_hosts)
    except ValueError:
        LOG.warning("Invalid MOMCOZY_VPN_IPS; VPN dashboard hosts were not added")
    if bind == "0.0.0.0" and not hosts:
        raise SystemExit("For remote MCP access configure exact MOMCOZY_ALLOWED_HOSTS and protect with TLS")
    if any(not re.fullmatch(r"[A-Za-z0-9.-]+(?::[0-9]+)?", v) for v in hosts):
        raise SystemExit("Allowed hosts must be literal hostnames or IPv4 addresses with optional port")
    # Fail before starting cameras if any configured bridge port is occupied.
    if any(c.port == port for c in configs):
        raise SystemExit("MCP port must differ from every configured bridge_port")
    for c in configs:
        try:
            check_bridge_port(c.port)
        except OSError as exc:
            raise SystemExit(
                f"Cannot listen on bridge port {c.port} for {c.id}: {exc.strerror} "
                "(stop conflicting listener or set a unique bridge_port in cameras.json)"
            ) from None
    os.umask(0o077)
    try:
        database = History("/data/detections.sqlite3")
    except sqlite3.Error:
        raise SystemExit("Cannot open /data metadata database; check directory ownership") from None
    try:
        event_db = ce.EventHistory("/data/activity.sqlite3")
        mqtt = ce.MQTT(mqtt_config) if mqtt_config else None
        push = ce.Push(push_config) if push_config else None
    except Exception:
        raise SystemExit("Cannot initialize activity or optional integrations; check config and dependencies") from None
    activity = ce.Activity(configs, flags, event_db, mqtt, push)
    try:
        regions = Regions("/data/person-regions.json", list(inventory.base))
    except (OSError, ValueError):
        raise SystemExit("Cannot read saved person regions; check /data/person-regions.json") from None
    cameras = {c.id: CameraRuntime(c, database, activity, regions) for c in configs}
    for cid, camera in cameras.items():
        camera.person_confidence = inventory.thresholds(cid)["person"]
    workers = [ce.ActivityWorker(camera, kind, activity, inventory.thresholds(camera.cfg.id))
               for camera in cameras.values() for kind in ("motion", "cry")
               if flags[camera.cfg.id][kind]]
    activity_stop = threading.Event()
    def expiration_loop():
        while not activity_stop.wait(3):
            activity.expire()
    expiration = threading.Thread(target=expiration_loop, daemon=True)
    detector = Detector(os.getenv("MOMCOZY_MODEL", DEFAULT_MODEL),
                        thresholds["person"], thresholds["person_image_size"], thresholds["person_low_light"])
    llm = None
    try:
        path = CONFIG / "llm.json"
        if path.exists() or path.is_symlink():
            settings = llm_settings(json.loads(private_file(CONFIG, "llm.json").read_text()), inventory.base,
                                    lambda name: private_file(CONFIG, name).read_text())
            if settings:
                allowed, images, profiles, cooldown, schedules = settings
                active_allowed = allowed & set(cameras)
                llm = LLMService((active_allowed,images,profiles,cooldown,{k:v for k,v in schedules.items() if k in active_allowed}), cameras, activity, regions)
                LOG.info("Optional BYOK inference enabled")
    except Exception:
        LOG.warning("Invalid private LLM configuration; BYOK disabled, local monitoring continues")
    try:
        vpn = VPNPanel("/data", port, bind, os.getenv("MOMCOZY_VPN_IPS", ""), cameras)
    except (OSError, ValueError):
        vpn = None
        LOG.warning("VPN panel unavailable; check data permissions and legacy VPN settings")
    def launch_camera(cfg):
        runtime = CameraRuntime(cfg, database, activity, regions)
        runtime.person_confidence = inventory.thresholds(cfg.id)["person"]
        activity.add_camera(cfg, {"motion": cfg.motion, "cry": cfg.cry})
        regions.add_camera(cfg.id)
        cameras[cfg.id] = runtime
        runtime.start(detector)
        for kind in ("motion", "cry"):
            if getattr(cfg, kind):
                worker = ce.ActivityWorker(runtime, kind, activity, inventory.thresholds(cfg.id))
                workers.append(worker)
                worker.start()
        if mqtt and mqtt.client.is_connected():
            try:
                activity.republish(mqtt)
            except Exception:
                LOG.warning("MQTT discovery refresh failed for %s", cfg.id)
    enrollment = Enrollment(DATA / "enrolled-cameras", cameras, port, launch_camera, inventory)
    try:
        timelapses = Timelapses(DATA / "timelapses", cameras)
    except (OSError, ValueError):
        LOG.warning("Timelapse storage unavailable; other camera features continue")
        timelapses = None
    recordings = telemetry = None
    try:
        recordings = Recordings(DATA / "recordings", cameras, timelapses, llm)
        activity.on_transition = recordings.on_event
    except (OSError,ValueError,TypeError,KeyError):
        LOG.warning("Recording storage unavailable; monitoring continues")
    try:
        path = CONFIG / "tuya-project.json"
        cfg = json.loads(private_file(CONFIG,path.name).read_text()) if path.exists() or path.is_symlink() else None
        telemetry = Telemetry(DATA,cameras,cfg,mqtt=mqtt)
    except (OSError,ValueError,TypeError,KeyError,sqlite3.Error):
        LOG.warning("Telemetry configuration unavailable; monitoring continues")
    app = make_app(cameras, detector, token, port, hosts, activity, regions, llm, vpn,
                   enrollment, timelapses, recordings, telemetry, inventory)
    if not detector.available():
        LOG.warning("Person model not installed; detection tools will report unavailable")
    try:
        if mqtt: mqtt.start(activity)
        if push: push.start()
        expiration.start()
        for camera in cameras.values():
            camera.start(detector)
        for worker in workers:
            worker.start()
        if llm: llm.start()
        if recordings: recordings.start()
        if telemetry: telemetry.start()
        uvicorn.run(app, host=bind, port=port, access_log=False, timeout_graceful_shutdown=20)
    finally:
        if recordings: recordings.stop()
        if telemetry: telemetry.stop()
        if timelapses: timelapses.stop()
        if llm: llm.stop()
        for camera in cameras.values():
            camera.stop.set()
        activity_stop.set()
        for worker in workers:
            if worker.thread.is_alive():
                worker.thread.join(timeout=6)
        for camera in cameras.values():
            if camera.thread is not None:
                camera.thread.join(timeout=8)
            if camera.frame_cache.thread.is_alive():
                camera.frame_cache.thread.join(timeout=6)
        if mqtt: mqtt.stop()
        if push and push.thread.is_alive(): push.stop()
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    raise SystemExit(main())
