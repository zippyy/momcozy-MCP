"""Local-only person inference, region settings, short-lived tracking and frame cache."""
from __future__ import annotations

import io
import json
import math
import os
from pathlib import Path
import select
import subprocess
import tempfile
import threading
import time

MAX_JPEG = 4_000_000
DEFAULT_MODEL = "/opt/models/yolo26m.onnx"
MODELS = ("yolo11n", "yolo26s", "yolo26m")


def validate_region(value):
    """A normalized xyxy rectangle or None, no camera-specific private information."""
    if value is None:
        return None
    if not isinstance(value, (list, tuple)) or len(value) != 4 or any(
        type(x) not in (int, float) or not math.isfinite(x) or not 0 <= x <= 1 for x in value
    ):
        raise ValueError("Use four normalized rectangle coordinates")
    x1, y1, x2, y2 = value
    if x2 - x1 < .079999 or y2 - y1 < .079999:
        raise ValueError("Region must cover at least 8% of each image dimension")
    return [round(float(x), 4) for x in value]


class Regions:
    def __init__(self, path, cameras):
        self.path = Path(path)
        self.cameras = set(cameras)
        self.lock = threading.Lock()
        self.values = {}
        if self.path.exists():
            raw = json.loads(self.path.read_text())
            if not isinstance(raw, dict):
                raise ValueError("Invalid saved detection regions")
            self.values = {key: validate_region(value) for key, value in raw.items()
                           if key in self.cameras and value is not None}

    def add_camera(self, camera):
        with self.lock:
            self.cameras.add(camera)

    def get(self, camera):
        with self.lock:
            value = self.values.get(camera)
            return list(value) if value is not None else None

    def put(self, camera, region):
        if camera not in self.cameras:
            raise ValueError("Unknown camera")
        region = validate_region(region)
        with self.lock:
            values = dict(self.values)
            if region is None:
                values.pop(camera, None)
            else:
                values[camera] = region
            # Atomic writes in the private mounted data directory, not the read-only config.
            fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".person-regions-")
            try:
                with os.fdopen(fd, "w") as f:
                    json.dump(values, f)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, self.path)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            self.values = values
        return region


class JpegParser:
    """Bounded parser for FFmpeg's MJPEG image2pipe output (no EXIF thumbnails)."""
    def __init__(self):
        self.buf = bytearray()

    def feed(self, chunk):
        self.buf.extend(chunk)
        frames = []
        while True:
            start = self.buf.find(b"\xff\xd8")
            if start < 0:
                self.buf[:] = self.buf[-1:]
                break
            if start:
                del self.buf[:start]
            end = self.buf.find(b"\xff\xd9", 2)
            if end < 0:
                if len(self.buf) > MAX_JPEG:
                    raise ValueError("Oversized JPEG")
                break
            if end + 2 > MAX_JPEG:
                raise ValueError("Oversized JPEG")
            frames.append(bytes(self.buf[:end+2]))
            del self.buf[:end+2]
        return frames


class FrameCache:
    """Keep the latest JPEG in RAM, never save video/audio or queue unbounded frames."""
    def __init__(self, camera):
        self.camera = camera
        self.lock = threading.Lock()
        self.frame = None
        self.stamp = 0
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.started = False
        self.persistent = False
        self.live_until = 0

    def ensure(self, persistent=False, live=False):
        with self.lock:
            self.persistent |= persistent
            if live:
                self.live_until = time.monotonic() + 10
            if not self.started:
                self.started = True
                self.thread.start()

    def target_fps(self):
        with self.lock:
            return 6 if time.monotonic() < self.live_until else 2 if self.persistent else 0

    def clear(self):
        with self.lock:
            self.frame = None
            self.stamp = 0

    def publish(self, frame):
        with self.lock:
            self.frame = frame
            self.stamp = time.monotonic()

    def latest(self, max_age=4):
        with self.lock:
            return self.frame if self.frame and time.monotonic() - self.stamp <= max_age else None

    def command(self, status, sample_fps=2):
        fps = status.get("fps", 25)
        if type(fps) is not int or not 1 <= fps <= 120:
            fps = 25
        return ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
                "-xerror", "-err_detect", "explode", "-rw_timeout", "10000000",
                "-threads", "2", "-f", self.camera.cfg.codec, "-framerate", str(fps),
                "-i", self.camera.base + "/video." + self.camera.cfg.codec,
                "-an", "-vf", f"fps={sample_fps},scale='min(1280,iw)':-2",
                "-threads", "1", "-c:v", "mjpeg", "-q:v", "4", "-f", "image2pipe", "pipe:1"]

    def run(self):
        stop = self.camera.stop
        while not stop.is_set():
            proc = None
            sample_fps = self.target_fps()
            if not sample_fps:
                stop.wait(.5)
                continue
            try:
                status = self.camera.status()
                if status["ready"]:
                    proc = subprocess.Popen(self.command(status, sample_fps), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                    parser = JpegParser()
                    deadline = time.monotonic() + 15
                    while not stop.is_set() and time.monotonic() < deadline and self.target_fps() == sample_fps:
                        if not select.select([proc.stdout], [], [], .5)[0]:
                            continue
                        chunk = os.read(proc.stdout.fileno(), 65536)
                        if not chunk:
                            break
                        for frame in parser.feed(chunk):
                            self.publish(frame)
                            deadline = time.monotonic() + 10
            except (OSError, ValueError, TypeError):
                pass
            finally:
                self.clear()
                if proc is not None:
                    if proc.poll() is None:
                        proc.terminate()
                        try:
                            proc.wait(timeout=3)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            proc.wait(timeout=3)
                    proc.stdout.close()
            stop.wait(.3 if self.target_fps() != sample_fps else 2)


def iou(a, b):
    overlap = max(0, min(a[2], b[2])-max(a[0], b[0])) * max(0, min(a[3], b[3])-max(a[1], b[1]))
    union = (a[2]-a[0])*(a[3]-a[1])+(b[2]-b[0])*(b[3]-b[1])-overlap
    return overlap / union if union > 0 else 0


def duplicate(a, b):
    """Merge full-frame and crop candidates using IoU or high crop containment."""
    if iou(a, b) >= .45:
        return True
    overlap = max(0, min(a[2], b[2])-max(a[0], b[0])) * max(0, min(a[3], b[3])-max(a[1], b[1]))
    areas = [(r[2]-r[0])*(r[3]-r[1]) for r in (a,b)]
    # Strong overlap even if the crop sees only a portion of the full person.
    return min(areas) > 0 and overlap/min(areas) >= .85 and max(areas)/min(areas) <= 4


def fuse(items):
    accepted = []
    for item in sorted(items, key=lambda item: item["confidence"], reverse=True):
        box = item["box_normalized"]
        match = next((v for v in accepted if duplicate(v["box_normalized"], box)), None)
        if match is None:
            accepted.append(dict(item))
        else:
            match["sources"] = sorted(set(match["sources"] + item["sources"]))
    return accepted[:100]


class RecentTracks:
    """Per-camera short-memory IoU association, not biometric identification.
    No prediction is promoted into a current detection.
    """
    def __init__(self, ttl=12):
        self.ttl = ttl
        self.tracks = {}
        self.next_id = 1

    def observe(self, detections, stamp=None):
        stamp = time.monotonic() if stamp is None else stamp
        self.tracks = {k:v for k,v in self.tracks.items() if stamp-v["stamp"] <= self.ttl}
        candidates = set(self.tracks)
        for item in detections:
            box = item["box_normalized"]
            match = max(candidates, key=lambda k:iou(box,self.tracks[k]["box"]), default=None)
            if match is not None and iou(box,self.tracks[match]["box"]) >= .2:
                candidates.remove(match)
                hits = self.tracks[match]["hits"] + 1
            else:
                match, hits = self.next_id, 1
                self.next_id += 1
            item["track_id"], item["track_hits"] = match, hits
            self.tracks[match] = {"stamp":stamp,"box":list(box),"hits":hits}
        recent = [{"track_id":k,"seconds_since_seen":round(stamp-v["stamp"],1),"observations":v["hits"]}
                  for k,v in self.tracks.items() if k in candidates]
        # Bound metadata even in pathological crowded frames.
        self.tracks = dict(sorted(self.tracks.items(),key=lambda kv:kv[1]["stamp"],reverse=True)[:100])
        return recent[:100]


class Detector:
    def __init__(self, path, confidence=.22, image_size=960, low_light=True):
        self.path = Path(path)
        self.confidence, self.image_size, self.low_light = confidence, image_size, low_light
        self.lock = threading.Lock()
        self.model = None

    def available(self):
        return self.path.suffix in (".pt", ".onnx") and self.path.is_file()

    def _predict(self, frame, rect, source, classes, confidence=None):
        prediction = self.model.predict(source=frame, classes=classes, conf=self.confidence if confidence is None else confidence,
                                        imgsz=self.image_size, rect=False, device="cpu", verbose=False,
                                        save=False, max_det=100)[0]
        items = []
        if prediction.boxes is not None:
            x1,y1,x2,y2 = rect
            for conf, xy in zip(prediction.boxes.conf.cpu().tolist(), prediction.boxes.xyxyn.cpu().tolist()):
                if not math.isfinite(conf) or len(xy)!=4 or not all(math.isfinite(v) for v in xy):
                    continue
                xx = [max(0,min(1, v)) for v in xy]
                box = [round(x1+xx[0]*(x2-x1),5), round(y1+xx[1]*(y2-y1),5),
                       round(x1+xx[2]*(x2-x1),5), round(y1+xx[3]*(y2-y1),5)]
                if box[2]>box[0] and box[3]>box[1]:
                    items.append({"confidence":round(float(conf),3),"box_normalized":box,"sources":[source]})
        return items

    def infer(self, jpg, region=None, confidence=None):
        from PIL import Image, ImageOps, ImageStat
        from ultralytics import YOLO, settings
        region = validate_region(region)
        with self.lock:
            started = time.monotonic()
            if self.model is None:
                settings.update({"sync": False})
                self.model = YOLO(str(self.path), task="detect")
            names = self.model.names
            if isinstance(names, list):
                names = dict(enumerate(names))
            classes = [int(k) for k,v in names.items() if str(v).lower() == "person"]
            if not classes:
                raise RuntimeError("No person class")
            frame = Image.open(io.BytesIO(jpg)).convert("RGB")
            w,h = frame.size
            predict = self._predict if confidence is None else lambda *args: self._predict(*args, confidence=confidence)
            candidates = predict(frame, (0,0,1,1), "full", classes)
            passes = ["full"]
            if region:
                x1,y1,x2,y2 = region
                pixels = (int(x1*w),int(y1*h),min(w,math.ceil(x2*w)),min(h,math.ceil(y2*h)))
                normalized = (pixels[0]/w,pixels[1]/h,pixels[2]/w,pixels[3]/h)
                crop = frame.crop(pixels)
                candidates += predict(crop, normalized, "region", classes)
                passes.append("region")
            # Only an extra pass when the ordinary target view missed and contrast is low.
            target = crop if region else frame
            rect = normalized if region else (0,0,1,1)
            target_hit = any("region" in v["sources"] for v in candidates) if region else bool(candidates)
            if self.low_light and not target_hit and ImageStat.Stat(target.convert("L")).stddev[0] < 32:
                enhanced = ImageOps.autocontrast(target, cutoff=1, preserve_tone=True)
                candidates += predict(enhanced, rect, "contrast_region" if region else "contrast_full", classes)
                passes.append("contrast_region" if region else "contrast_full")
            items = fuse(candidates)
            return {"person_count":len(items),"detections":items,"model":self.path.name,
                    "inference_ms":round((time.monotonic()-started)*1000,1),"passes":passes}
