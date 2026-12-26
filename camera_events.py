"""Local motion/audio classifications and opt-in metadata integrations."""
from __future__ import annotations

from collections import deque
import datetime as dt
import json
import logging
import math
import os
from pathlib import Path
import queue
import re
import select
import sqlite3
import subprocess
import threading
import time
import urllib.request
from urllib.parse import urlsplit
import zipfile

LOG = logging.getLogger("momcozy.events")
KINDS = ("person", "motion", "cry")
YAMNET = Path("/opt/models/yamnet.tflite")
MODEL_URL = "https://storage.googleapis.com/mediapipe-models/audio_classifier/yamnet/float32/1/yamnet.tflite"
LABEL = "Baby cry, infant cry"
WIDTH, HEIGHT = 160, 90
AUDIO_SAMPLES = 15600
DIAGNOSTIC_SECONDS = 300
WARNING = "Experimental activity classification; not an infant safety, breathing or medical assessment."


def timestamp():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def bounded_number(value, low, high):
    if type(value) not in (float, int) or not math.isfinite(value) or not low <= value <= high:
        raise ValueError("Feature threshold outside supported range")
    return value


def bounded_int(value, low, high):
    if type(value) is not int:
        raise ValueError("Expected an integer threshold")
    return bounded_number(value, low, high)


def settings(raw, camera_ids, read_secret):
    """Normalize only supported configuration. Missing features remain off."""
    if not isinstance(raw, dict):
        raise ValueError("Invalid features configuration")
    cams = raw.get("cameras", {})
    if not isinstance(cams, dict) or set(cams) - set(camera_ids):
        raise ValueError("Unknown camera in features configuration")
    result = {}
    for camera in camera_ids:
        v = cams.get(camera, {})
        if not isinstance(v, dict) or set(v) - {"motion", "cry"} or any(type(x) is not bool for x in v.values()):
            raise ValueError("Camera feature flags must be booleans")
        result[camera] = {k: v.get(k, False) for k in ("motion", "cry")}
    motion = raw.get("motion", {})
    cry = raw.get("cry", {})
    person = raw.get("person", {})
    if not all(isinstance(v, dict) for v in (motion, cry, person)):
        raise ValueError("Invalid feature thresholds")
    if type(person.get("low_light", True)) is not bool:
        raise ValueError("person.low_light must be boolean")
    thresholds = {
        "motion": bounded_number(motion.get("changed_fraction", .018), .005, .5),
        "pixel_delta": bounded_int(motion.get("pixel_delta", 14), 5, 100),
        "cry": bounded_number(cry.get("confidence", .20), .05, .99),
        "cry_confirm_windows": bounded_int(cry.get("confirm_windows", 2), 1, 4),
        "cry_max_gain": bounded_number(cry.get("max_gain", 6.0), 1, 12),
        "cry_min_rms_dbfs": bounded_number(cry.get("min_rms_dbfs", -65), -90, -30),
        "person": bounded_number(person.get("confidence", .22), .05, .9),
        "person_low_light": person.get("low_light", True),
        "person_image_size": bounded_int(person.get("image_size", 960), 320, 1280),
    }
    if thresholds["person_image_size"] % 32:
        raise ValueError("Person image size must be a multiple of 32")
    mqtt = raw.get("mqtt", {})
    ntfy = raw.get("ntfy", {})
    if not isinstance(mqtt, dict) or not isinstance(ntfy, dict):
        raise ValueError("Invalid integration settings")
    for cfg in (mqtt, ntfy):
        if type(cfg.get("enabled", False)) is not bool:
            raise ValueError("Integration enabled must be boolean")
    mq = None
    if mqtt.get("enabled"):
        host = mqtt.get("host")
        instance = mqtt.get("instance", "momcozy")
        prefix = mqtt.get("discovery_prefix", "homeassistant")
        if not isinstance(host, str) or not re.fullmatch(r"[a-zA-Z0-9.-]+", host):
            raise ValueError("MQTT broker hostname or IPv4 required")
        if not isinstance(instance, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", instance):
            raise ValueError("Invalid MQTT instance")
        if not isinstance(prefix, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", prefix):
            raise ValueError("Invalid MQTT discovery prefix")
        tls = mqtt.get("tls", True)
        if type(tls) is not bool:
            raise ValueError("MQTT tls must be boolean")
        port = mqtt.get("port", 8883 if tls else 1883)
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("Invalid MQTT port")
        user = mqtt.get("username")
        password = read_secret(mqtt["password_file"]) if mqtt.get("password_file") else None
        if user is not None and (not isinstance(user, str) or not user or not password):
            raise ValueError("MQTT username requires a private password file")
        if password is not None and user is None:
            raise ValueError("MQTT username required with password")
        mq = dict(host=host, port=port, tls=tls, instance=instance, prefix=prefix, user=user, password=password)
    push = None
    if ntfy.get("enabled"):
        url = ntfy.get("url", "")
        if not isinstance(url, str):
            raise ValueError("Invalid ntfy URL")
        u = urlsplit(url)
        if (u.scheme != "https" or not u.hostname or u.username or u.password or u.query or u.fragment
                or not re.fullmatch(r"/[A-Za-z0-9_-]{1,128}", u.path)):
            raise ValueError("Use a private HTTPS ntfy topic URL, without credentials or query")
        token = read_secret(ntfy.get("token_file", "ntfy-token"))
        if not re.fullmatch(r"[A-Za-z0-9_-]{16,256}", token):
            raise ValueError("Invalid ntfy token")
        kinds = ntfy.get("events", ["cry"])
        if not isinstance(kinds, list) or not kinds or any(k not in KINDS for k in kinds):
            raise ValueError("Invalid push event types")
        cooldown = ntfy.get("cooldown_seconds", 120)
        if type(cooldown) is not int or not 30 <= cooldown <= 3600:
            raise ValueError("Use push cooldown of 30–3600 seconds")
        push = dict(url=url, token=token, kinds=set(kinds), cooldown=cooldown)
    return result, thresholds, mq, push


class EventHistory:
    def __init__(self, path):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.lock = threading.Lock()
        with self.db:
            self.db.execute("CREATE TABLE IF NOT EXISTS activity_events (seq INTEGER PRIMARY KEY, camera_id TEXT NOT NULL, metadata TEXT NOT NULL)")
            self.db.execute("CREATE INDEX IF NOT EXISTS activity_camera ON activity_events (camera_id,seq)")

    def append(self, camera, event):
        with self.lock, self.db:
            self.db.execute("INSERT INTO activity_events(camera_id,metadata) VALUES (?,?)", (camera, json.dumps(event)))
            self.db.execute("DELETE FROM activity_events WHERE camera_id=? AND seq NOT IN (SELECT seq FROM activity_events WHERE camera_id=? ORDER BY seq DESC LIMIT 1000)", (camera, camera))

    def recent(self, camera, limit):
        with self.lock:
            return [json.loads(row[0]) for row in self.db.execute(
                "SELECT metadata FROM activity_events WHERE camera_id=? ORDER BY seq DESC LIMIT ?", (camera, limit))]


class Activity:
    """State is never restored from history as live. Unavailable is distinct from false."""
    def __init__(self, cameras, flags, db, mqtt=None, push=None):
        self.db, self.flags, self.mqtt, self.push = db, flags, mqtt, push
        self.lock = threading.Lock()
        self.on_transition = None
        self.states = {}
        self.freshness = {}
        self.observations = {}
        self.ttl = {}
        for c in cameras:
            self.add_camera(c, flags[c.id])

    def add_camera(self, c, flags):
        with self.lock:
            self.flags[c.id] = flags
            for kind in KINDS:
                key = (c.id, kind)
                if key in self.states:
                    continue
                enabled = kind == "person" or flags[kind]
                self.states[key] = dict(camera_id=c.id, kind=kind, active=None, score=None,
                                        timestamp=None, status="waiting" if enabled else "disabled")
                self.observations[key] = deque(maxlen=1024)
                self.ttl[key] = max(60, c.interval * 2 + 30) if kind == "person" else 12

    def update(self, camera, kind, active, score=None, status=None, stale_before=None, metrics=None):
        key = (camera, kind)
        with self.lock:
            old = self.states[key]
            if old["status"] == "disabled":
                return
            # Recheck freshness under the same lock to avoid racing a live sample.
            if stale_before is not None and self.freshness.get(key, 0) >= stale_before:
                return
            reason = status or ("available" if active is not None else "unavailable")
            # A warming-up observation can have a usable score but no confirmed state.
            if active is None and reason != "warming_up":
                score = None
            if score is not None and not math.isfinite(float(score)):
                score = None
            measurements = {
                k: round(float(v), 4) for k, v in (metrics or {}).items()
                if k in {"threshold", "audio_rms_dbfs", "audio_peak_dbfs", "gain_db",
                         "raw_score", "boosted_score", "audio_gate_dbfs"}
                and type(v) in (int, float) and math.isfinite(v)
            }
            changed = active is not old["active"] or reason != old["status"]
            event = dict(camera_id=camera, kind=kind, active=active,
                         score=None if score is None else round(float(score), 4),
                         timestamp=timestamp(), status=reason)
            if measurements:
                event["metrics"] = measurements
            self.states[key] = event
            observed_at = time.monotonic()
            self.freshness[key] = observed_at
            if score is not None:
                samples = self.observations[key]
                while samples and samples[0][0] < observed_at - DIAGNOSTIC_SECONDS:
                    samples.popleft()
                samples.append((observed_at, event["score"], measurements.get("audio_rms_dbfs")))
            if changed:
                try:
                    self.db.append(camera, event)
                except sqlite3.Error:
                    LOG.warning("Activity history write failed")
                if self.mqtt:
                    try:
                        self.mqtt.publish_state(event)
                    except Exception:
                        LOG.warning("MQTT publication failed")
                if active is True and old["active"] is not True and self.push:
                    self.push.submit(event)
                if active is True and old["active"] is not True and self.on_transition:
                    try:
                        self.on_transition(event)
                    except Exception:
                        LOG.warning("Recording event queue unavailable")

    def current(self, camera=None):
        with self.lock:
            result = []
            cutoff = time.monotonic() - DIAGNOSTIC_SECONDS
            for key, state in self.states.items():
                if camera is not None and camera != key[0]:
                    continue
                value = dict(state)
                measurements = dict(state.get("metrics", {}))
                samples = self.observations[key]
                while samples and samples[0][0] < cutoff:
                    samples.popleft()
                if samples:
                    measurements["peak_score_5m"] = max(row[1] for row in samples)
                    measurements["samples_5m"] = len(samples)
                    levels = [row[2] for row in samples if row[2] is not None]
                    if levels:
                        measurements["peak_audio_rms_dbfs_5m"] = max(levels)
                if measurements:
                    value["metrics"] = measurements
                result.append(value)
            return result

    def republish(self, mqtt):
        with self.lock:
            for state in self.states.values():
                topic, payload = mqtt.discovery(state)
                mqtt.client.publish(topic, json.dumps(payload), qos=1, retain=True)
                mqtt.publish_state(state)

    def recent(self, camera, limit=50):
        return self.db.recent(camera, limit)

    def expire(self):
        now = time.monotonic()
        with self.lock:
            stale = [(k, now-self.ttl[k]) for k, v in self.states.items()
                     if v["active"] is not None and self.freshness.get(k, 0) < now-self.ttl[k]]
        for (camera, kind), cutoff in stale:
            self.update(camera, kind, None, status="stale", stale_before=cutoff)


class Latch:
    """Consecutive-run hysteresis; unknown until the first confirmed observation."""
    def __init__(self, on=2, off=3):
        self.on, self.off = on, off
        self.active = None
        self.hits = self.misses = 0

    def feed(self, hit):
        self.hits = self.hits + 1 if hit else 0
        self.misses = self.misses + 1 if not hit else 0
        if self.hits >= self.on:
            self.active = True
        elif self.misses >= self.off:
            self.active = False
        return self.active


def motion_fraction(previous, current, pixel_delta):
    if len(previous) != WIDTH*HEIGHT or len(current) != len(previous):
        raise ValueError("Invalid grayscale frame")
    # Exclude top 10% where the camera timestamp can change every second.
    start = WIDTH * (HEIGHT//10)
    count = sum(abs(a-b) >= pixel_delta for a,b in zip(previous[start:],current[start:]))
    return count / (len(current)-start)


class CryModel:
    """Pinned Google MediaPipe YAMNet TFLite model; 16 kHz float waveform."""
    def __init__(self, path=YAMNET):
        import numpy as np
        from ai_edge_litert.interpreter import Interpreter
        self.np = np
        # MediaPipe includes associated label file in the appended ZIP.
        with zipfile.ZipFile(path) as z:
            names = [n for n in z.namelist() if n.endswith("yamnet_label_list.txt")]
            if len(names) != 1 or z.getinfo(names[0]).file_size > 100_000:
                raise ValueError("Missing YAMNet label metadata")
            labels = z.read(names[0]).decode("utf-8-sig").splitlines()
        if len(labels) != 521 or labels.count(LABEL) != 1:
            raise ValueError("Unexpected YAMNet label mapping")
        self.index = labels.index(LABEL)
        self.model = Interpreter(model_path=str(path), num_threads=1)
        self.model.allocate_tensors()
        inp = self.model.get_input_details()
        out = self.model.get_output_details()
        if len(inp) != 1 or inp[0]["dtype"] != np.float32 or int(np.prod(inp[0]["shape"])) != 15600:
            raise ValueError("Unexpected YAMNet input")
        valid = [x for x in out if x["dtype"] == np.float32 and int(np.prod(x["shape"])) == len(labels)]
        if len(valid) != 1:
            raise ValueError("Unexpected YAMNet output")
        self.input, self.output = inp[0], valid[0]

    def score(self, data):
        np = self.np
        samples = np.frombuffer(data, dtype="<f4")
        if len(samples) != 15600 or not np.isfinite(samples).all():
            raise ValueError("Invalid audio window")
        self.model.set_tensor(self.input["index"], np.clip(samples, -1, 1).reshape(self.input["shape"]))
        self.model.invoke()
        value = float(self.model.get_tensor(self.output["index"]).reshape(-1)[self.index])
        if not math.isfinite(value) or not 0 <= value <= 1:
            raise ValueError("Invalid classification score")
        return value

    def observe(self, data, max_gain, min_rms_dbfs):
        """Score original and cautiously amplified audio; report levels without retaining samples."""
        np = self.np
        samples = np.frombuffer(data, dtype="<f4")
        if len(samples) != AUDIO_SAMPLES or not np.isfinite(samples).all():
            raise ValueError("Invalid audio window")
        samples = np.clip(samples, -1, 1)
        centered = samples - samples.mean()
        rms = float(np.sqrt(np.mean(centered ** 2)))
        peak = float(np.max(np.abs(centered)))
        rms_db = 20 * math.log10(max(rms, 1e-6))
        peak_db = 20 * math.log10(max(peak, 1e-6))
        raw_score = self.score(data)
        gain = 1.0
        boosted_score = raw_score
        if rms_db >= min_rms_dbfs and rms > 0 and peak > 0:
            # Aim for -22 dBFS RMS, but never overdrive peaks or amplify silence.
            gain = max(1.0, min(max_gain, .08 / rms, .98 / peak))
            if gain > 1.05:
                boosted_score = self.score((centered * gain).astype("<f4").tobytes())
            else:
                gain = 1.0
        return max(raw_score, boosted_score), {
            "raw_score": raw_score, "boosted_score": boosted_score,
            "gain_db": 20 * math.log10(gain), "audio_rms_dbfs": rms_db,
            "audio_peak_dbfs": peak_db, "audio_gate_dbfs": min_rms_dbfs,
        }


def install_model(path=YAMNET):
    path.parent.mkdir(parents=True, exist_ok=True)
    with urllib.request.urlopen(MODEL_URL, timeout=45) as r:
        data = r.read(8_000_001)
    if not 1_000_000 <= len(data) <= 8_000_000 or data[4:8] != b"TFL3":
        raise ValueError("Unexpected model download")
    path.write_bytes(data)
    path.chmod(0o644)
    path.parent.chmod(0o755)
    # Verify interpreter and label mapping at image build, not first alert.
    print("YAMNet smoke score:", CryModel(path).score(bytes(15600*4)))


def read_window(proc, size, stop, timeout=12):
    """Bounded, stop-aware read; never persist or log raw frames."""
    data = bytearray()
    deadline = time.monotonic() + timeout
    while len(data) < size and not stop.is_set():
        if time.monotonic() >= deadline:
            return None
        readable, _, _ = select.select([proc.stdout], [], [], .5)
        if not readable:
            continue
        chunk = os.read(proc.stdout.fileno(), size-len(data))
        if not chunk:
            return None
        data.extend(chunk)
    return bytes(data) if len(data) == size else None


class ActivityWorker:
    def __init__(self, camera, kind, activity, thresholds):
        self.camera, self.kind, self.activity, self.thresholds = camera, kind, activity, thresholds
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.stop = camera.stop

    def start(self):
        self.thread.start()

    def command(self, st):
        base = self.camera.base
        cmd = ["ffmpeg","-nostdin","-hide_banner","-loglevel","error","-xerror","-rw_timeout","10000000"]
        if self.kind == "motion":
            if not st.get("ready"):
                return None
            return cmd + ["-err_detect","explode","-f",self.camera.cfg.codec,
                "-framerate",str(st.get("fps") or 25),"-threads","2","-i",base+"/video."+self.camera.cfg.codec,
                "-an","-vf",f"fps=2,scale={WIDTH}:{HEIGHT},format=gray",
                "-c:v","rawvideo","-pix_fmt","gray","-threads","1","-f","rawvideo","pipe:1"]
        rate, channels = st.get("audio_sample_rate"), st.get("audio_channels")
        if not st.get("audio_ready") or type(rate) is not int or not 8000<=rate<=48000 or type(channels) is not int or not 1<=channels<=8:
            return None
        return cmd + ["-f","s16le","-ar",str(rate),"-ac",str(channels),"-i",base+"/audio.pcm",
                      "-vn","-ar","16000","-ac","1","-c:a","pcm_f32le","-f","f32le","pipe:1"]

    def run(self):
        model = None
        if self.kind == "cry":
            try:
                model = CryModel()
            except Exception:
                self.activity.update(self.camera.cfg.id, self.kind, None, status="model_unavailable")
                return
        while not self.stop.is_set():
            proc = None
            try:
                cmd = self.command(self.camera.status())
                if cmd is None:
                    self.activity.update(self.camera.cfg.id, self.kind, None, status="waiting_for_media")
                    self.stop.wait(3)
                    continue
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                latch = (Latch(on=2, off=3) if self.kind == "motion"
                         else Latch(on=self.thresholds["cry_confirm_windows"], off=6))
                previous = None
                # Half-window stride provides 50% overlap for cries that straddle boundaries.
                size = WIDTH*HEIGHT if self.kind == "motion" else AUDIO_SAMPLES*2
                while not self.stop.is_set():
                    data = read_window(proc, size, self.stop)
                    if data is None:
                        break
                    if self.kind == "motion":
                        old, previous = previous, data
                        if old is None:
                            continue
                        score = motion_fraction(old, data, self.thresholds["pixel_delta"])
                        metrics = {}
                        eligible = True
                    else:
                        old, previous = previous, data
                        if old is None:
                            continue
                        score, metrics = model.observe(old + data, self.thresholds["cry_max_gain"],
                                                       self.thresholds["cry_min_rms_dbfs"])
                        eligible = metrics["audio_rms_dbfs"] >= self.thresholds["cry_min_rms_dbfs"]
                    metrics["threshold"] = self.thresholds[self.kind]
                    state = latch.feed(eligible and score >= self.thresholds[self.kind])
                    self.activity.update(self.camera.cfg.id, self.kind, state, score,
                                         "available" if state is not None else "warming_up",
                                         metrics=metrics)
            except Exception:
                LOG.warning("%s worker unavailable for %s", self.kind, self.camera.cfg.id)
            finally:
                if proc is not None:
                    if proc.poll() is None:
                        proc.terminate()
                        try:
                            proc.wait(timeout=3)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            proc.wait(timeout=3)
                    if proc.stdout:
                        proc.stdout.close()
            if not self.stop.is_set():
                self.activity.update(self.camera.cfg.id, self.kind, None, status="media_unavailable")
                self.stop.wait(3)


class MQTT:
    def __init__(self, cfg):
        import paho.mqtt.client as mqtt
        self.cfg, self.activity = cfg, None
        self.root = "momcozy/" + cfg["instance"]
        self.available = self.root + "/availability"
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="momcozy-" + cfg["instance"])
        if cfg["tls"]:
            self.client.tls_set()
        if cfg["user"]:
            self.client.username_pw_set(cfg["user"], cfg["password"])
        self.client.will_set(self.available, "offline", qos=1, retain=True)
        self.client.max_queued_messages_set(256)
        self.client.reconnect_delay_set(2, 60)
        self.client.on_connect = self.on_connect

    def topic(self, state):
        return f"{self.root}/{state['camera_id']}/{state['kind']}"

    def discovery(self, state):
        camera, kind = state["camera_id"], state["kind"]
        topic = self.topic(state)
        ident = f"momcozy_{self.cfg['instance']}_{camera}_{kind}"
        payload = dict(name={"person":"Person detected","motion":"Motion","cry":"Cry-like audio"}[kind],
                       unique_id=ident, state_topic=topic+"/state", payload_on="ON", payload_off="OFF",
                       availability=[{"topic":self.available},{"topic":topic+"/availability"}],
                       availability_mode="all",
                       device={"identifiers":[f"momcozy_{self.cfg['instance']}_{camera}"],
                               "name":camera,"manufacturer":"Momcozy","model":"BM04"})
        if kind=="motion": payload["device_class"]="motion"
        if kind=="cry": payload["device_class"]="sound"
        return self.cfg["prefix"]+"/binary_sensor/"+ident+"/config", payload

    def publish_state(self, state):
        if not self.client.is_connected():
            return
        topic = self.topic(state)
        active = state["active"]
        # Never advertise an unobserved or stale negative as OFF.
        if active is not None:
            self.client.publish(topic+"/state","ON" if active else "OFF",qos=1,retain=True)
        self.client.publish(topic+"/availability","online" if active is not None else "offline",qos=1,retain=True)

    def publish_temperature(self, camera, sample):
        if not self.client.is_connected():
            return
        topic = f"{self.root}/{camera}/temperature"
        ident = f"momcozy_{self.cfg['instance']}_{camera}_temperature"
        payload = dict(name="Reported temperature",unique_id=ident,state_topic=topic+"/state",
                       unit_of_measurement="°C",device_class="temperature",state_class="measurement",
                       expire_after=180, availability=[{"topic":self.available},{"topic":topic+"/availability"}],
                       availability_mode="all",device={"identifiers":[f"momcozy_{self.cfg['instance']}_{camera}"],
                       "name":camera,"manufacturer":"Momcozy","model":"BM04"})
        self.client.publish(self.cfg["prefix"]+"/sensor/"+ident+"/config",json.dumps(payload),qos=1,retain=True)
        if sample is not None:
            # Do not retain samples across reconnects; no false current state.
            self.client.publish(topic+"/state",str(sample["celsius"]),qos=1,retain=False)
        self.client.publish(topic+"/availability","online" if sample is not None else "offline",qos=1,retain=True)

    def on_connect(self, client, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            LOG.warning("MQTT connection rejected")
            return
        client.publish(self.available,"offline",qos=1,retain=True)
        if self.activity:
            try:
                self.activity.republish(self)
            except Exception:
                LOG.warning("MQTT discovery publication failed")
                return
        client.publish(self.available,"online",qos=1,retain=True)
        LOG.info("Home Assistant MQTT connected")

    def start(self, activity):
        self.activity = activity
        self.client.connect_async(self.cfg["host"], self.cfg["port"], keepalive=30)
        self.client.loop_start()

    def stop(self):
        try:
            if self.client.is_connected():
                self.client.publish(self.available,"offline",qos=1,retain=True).wait_for_publish(timeout=3)
        except Exception:
            pass
        self.client.disconnect()
        self.client.loop_stop()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Push:
    def __init__(self, cfg):
        self.cfg = cfg
        self.queue = queue.Queue(maxsize=64)
        self.last = {}
        self.lock = threading.Lock()
        self.shutdown = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)

    def start(self):
        self.thread.start()

    def submit(self, event):
        key = (event["camera_id"],event["kind"])
        if key[1] not in self.cfg["kinds"] or event["active"] is not True:
            return
        with self.lock:
            now = time.monotonic()
            if now-self.last.get(key, -math.inf) < self.cfg["cooldown"]:
                return
            try:
                self.queue.put_nowait(dict(event))
                self.last[key] = now
            except queue.Full:
                LOG.warning("Notification queue full")

    def send(self, event):
        desc = {"cry":"Possible cry-like audio","motion":"Motion detected","person":"Person detected"}
        body = f"{desc[event['kind']]} on {event['camera_id']}. Check the camera; not a safety assessment."
        req = urllib.request.Request(self.cfg["url"],data=body.encode(),method="POST",
                headers={"Authorization":"Bearer "+self.cfg["token"],"Title":"Momcozy activity","Content-Type":"text/plain; charset=utf-8"})
        with urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect()).open(req,timeout=8) as r:
            if not 200<=r.status<300:
                raise OSError("Notification rejected")

    def run(self):
        while not self.shutdown.is_set():
            try:
                event = self.queue.get(timeout=.5)
            except queue.Empty:
                continue
            try:
                self.send(event)
                LOG.info("Push notification delivered for %s (%s)", event["camera_id"], event["kind"])
            except Exception:
                LOG.warning("Push notification delivery failed")

    def stop(self):
        self.shutdown.set()
        self.thread.join(timeout=9)


if __name__ == "__main__":
    install_model()
