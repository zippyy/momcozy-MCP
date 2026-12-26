"""Optional Tuya project-backed BM04 telemetry/control. No guessed numeric DPs.

The operator must have a Tuya cloud project authorized for their own camera(s).
Only use device-reported specifications for standard semantic DPs. LAN media
continues independently; this module never supplies fabricated readings.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import math
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time
import urllib.request
from urllib.parse import quote

from camera_media import stamp

LOG = logging.getLogger("momcozy.telemetry")
REGIONS = {"us": "openapi.tuyaus.com", "us-east": "openapi-ueaz.tuyaus.com",
           "eu": "openapi.tuyaeu.com", "eu-west": "openapi-weaz.tuyaeu.com",
           "cn": "openapi.tuyacn.com", "in": "openapi.tuyain.com"}
DIRECTIONS = {"up":"0", "right":"2", "down":"4", "left":"6"}
TEMP_CODES = ("temp_current", "temperature", "sensor_temperature", "temperature_current", "temp_current_f")
ID = re.compile(r"[a-zA-Z0-9_-]{1,128}\Z")


class CloudError(RuntimeError):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def signature(secret, client, token, t, nonce, method, path, body):
    content = method + "\n" + hashlib.sha256(body).hexdigest() + "\n\n" + path
    return hmac.new(secret.encode(), (client + token + t + nonce + content).encode(), hashlib.sha256).hexdigest().upper()


class TuyaProject:
    def __init__(self, cfg):
        if not isinstance(cfg, dict) or cfg.get("region") not in REGIONS:
            raise ValueError("Invalid Tuya project region")
        self.client, self.secret = cfg.get("access_id"), cfg.get("access_secret")
        if not all(isinstance(v, str) and 8 <= len(v) <= 128 and ID.fullmatch(v) for v in (self.client,self.secret)):
            raise ValueError("Invalid Tuya project credentials")
        self.base = "https://" + REGIONS[cfg["region"]]
        self.token, self.expires = "", 0
        self.lock = threading.RLock()
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

    def _request(self, method, path, token="", data=None):
        body = json.dumps(data, separators=(",", ":")).encode() if data is not None else b""
        t, nonce = str(int(time.time()*1000)), secrets.token_hex(16)
        headers = {"client_id":self.client,"t":t,"nonce":nonce,"sign_method":"HMAC-SHA256",
                   "sign":signature(self.secret,self.client,token,t,nonce,method,path,body)}
        if token:
            headers["access_token"] = token
        if data is not None:
            headers["Content-Type"] = "application/json"
        try:
            req = urllib.request.Request(self.base+path,data=body if data is not None else None,
                                         headers=headers,method=method)
            with self.opener.open(req, timeout=5) as response:
                raw = response.read(1_048_577)
            if len(raw)>1_048_576:
                raise CloudError("Tuya response too large")
            result = json.loads(raw)
        except (OSError, ValueError, TypeError):
            raise CloudError("Tuya project request unavailable") from None
        if not isinstance(result,dict) or result.get("success") is not True:
            # Never echo upstream payload or credentials. Numeric code is safe.
            code = result.get("code") if isinstance(result,dict) else None
            raise CloudError("Tuya project request rejected" + (f" (code {code})" if type(code) is int else ""))
        return result.get("result")

    def request(self, method, path, data=None):
        with self.lock:
            if time.monotonic() >= self.expires:
                result = self._request("GET", "/v1.0/token?grant_type=1")
                if not isinstance(result,dict) or not isinstance(result.get("access_token"),str) or type(result.get("expire_time")) is not int:
                    raise CloudError("Tuya project authentication unavailable")
                self.token = result["access_token"]
                self.expires = time.monotonic()+max(1,min(7200,result["expire_time"])-30)
            token = self.token
        return self._request(method,path,token,data)

    @staticmethod
    def path(device, suffix):
        if not isinstance(device,str) or not ID.fullmatch(device):
            raise ValueError("Invalid Tuya device identifier")
        return "/v1.0/iot-03/devices/"+quote(device,safe="")+"/"+suffix

    def specification(self, device):
        return self.request("GET", self.path(device, "specification"))

    def status(self, device):
        return self.request("GET", self.path(device, "status"))

    def commands(self, device, commands):
        result = self.request("POST", self.path(device,"commands"), {"commands":commands})
        if result is not True:
            raise CloudError("Tuya command not acknowledged")


def entries(raw):
    if not isinstance(raw,list):
        return {}
    return {x["code"]:x for x in raw if isinstance(x,dict) and isinstance(x.get("code"),str)}


def values(item):
    try:
        v = item.get("values",{})
        v = json.loads(v) if isinstance(v,str) else v
        return v if isinstance(v,dict) else {}
    except (TypeError,ValueError):
        return {}


def ranges(item):
    r = values(item).get("range",[])
    return [v for v in r if isinstance(v,str)] if isinstance(r,list) and str(item.get("type","")).lower()=="enum" else []


def capability(spec, requested_temp=None):
    spec = spec if isinstance(spec,dict) else {}
    st, fn = entries(spec.get("status")),entries(spec.get("functions"))
    valid = {}
    for code, item in st.items():
        if code not in TEMP_CODES and code != requested_temp:
            continue
        v=values(item)
        unit=v.get("unit")
        scale=v.get("scale")
        if (str(item.get("type","")).lower() not in ("integer","value") or
            unit not in ("℃","°C","C","celsius","℉","°F","F","fahrenheit") or type(scale) is not int or not 0<=scale<=3):
            continue
        valid[code] = {"code":code,"unit":"C" if unit in ("℃","°C","C","celsius") else "F",
                       "scale":scale, "min":v.get("min"), "max":v.get("max")}
    temp = valid.get(requested_temp) if requested_temp else (next(iter(valid.values())) if len(valid)==1 else None)
    def direction_cap(code, stop, mapping):
        motion = ranges(fn.get(code,{}))
        if str(fn.get(stop,{}).get("type","")).lower() not in ("boolean","bool"):
            return []
        return [k for k,v in mapping.items() if v in motion]
    night = ranges(fn.get("basic_nightvision",{}))
    return {"temperature":temp, "temperature_candidates":sorted(valid),
            "ptz":direction_cap("ptz_control","ptz_stop",DIRECTIONS),
            "zoom":[],  # Mechanical zoom mapping not verified for BM04.
            "night_vision":[k for k,v in {"auto":"0","off":"1","on":"2"}.items() if v in night]}


def reading(spec, rows):
    if not spec:
        return None
    v = entries(rows).get(spec["code"],{}).get("value")
    if type(v) not in (float,int) or not math.isfinite(v):
        return None
    for key,op in (("min",lambda a,b:a<b),("max",lambda a,b:a>b)):
        limit=spec[key]
        if type(limit) in (int,float) and op(v,limit):
            return None
    temp=v/(10**spec["scale"])
    c=temp if spec["unit"]=="C" else (temp-32)*5/9
    # Reject implausible indoor-sensor values, never clamp to an invented reading.
    if not -50<=c<=100:
        return None
    return {"celsius":round(c,2),"fahrenheit":round(c*9/5+32,2),"retrieved_at":stamp(),
            "source":"Tuya reported status (retrieval time, not sensor measurement time)"}


class Telemetry:
    def __init__(self, root, cameras, cfg=None, project=None, mqtt=None):
        self.cameras=cameras
        self.mqtt=mqtt
        cfg=cfg or {}
        self.config=cfg.get("cameras",{})
        if not isinstance(self.config,dict) or len(self.config)>8:
            raise ValueError("Invalid telemetry camera configuration")
        for cid, item in self.config.items():
            if not isinstance(item,dict) or set(item)-{"temperature_code","allow_controls"}:
                raise ValueError("Invalid telemetry camera configuration")
            if type(item.get("allow_controls",False)) is not bool or ("temperature_code" in item and not ID.fullmatch(item["temperature_code"])):
                raise ValueError("Invalid telemetry capability options")
        self.project=project or (TuyaProject(cfg) if cfg else None)
        self.lock=threading.RLock()
        self.cache={}
        self.control_locks={}
        self.stop_event=threading.Event()
        self.thread=None
        self.db=sqlite3.connect(Path(root)/"telemetry.sqlite3",check_same_thread=False)
        with self.db:
            self.db.execute("CREATE TABLE IF NOT EXISTS temperature (seq INTEGER PRIMARY KEY,camera TEXT,payload TEXT)")
            self.db.execute("CREATE INDEX IF NOT EXISTS temperature_camera ON temperature(camera,seq)")

    def device(self,cid):
        if cid not in self.config or cid not in self.cameras or self.project is None:
            raise CloudError("Configure an authorized Tuya project for this camera")
        d=json.loads(self.cameras[cid].cfg.credentials.read_text())["device_id"]
        if not ID.fullmatch(d):
            raise ValueError("Invalid device ID")
        return d

    def refresh(self,cid):
        dev=self.device(cid)
        with self.lock:
            old=self.cache.get(cid,{})
        caps=old.get("capabilities",{})
        try:
            if not caps or time.monotonic()-old.get("spec_at",0)>3600:
                caps=capability(self.project.specification(dev),self.config[cid].get("temperature_code"))
                spec_at=time.monotonic()
            else:
                spec_at=old["spec_at"]
            sample=reading(caps["temperature"],self.project.status(dev))
            with self.lock:
                self.cache[cid]={"capabilities":caps,"spec_at":spec_at,"last":time.monotonic(),"temperature":sample,
                                 "error":None if sample else "No verified temperature reading reported"}
                if sample and time.monotonic()-old.get("stored_at",-1e9)>=300:
                    with self.db:
                        self.db.execute("INSERT INTO temperature(camera,payload) VALUES (?,?)",(cid,json.dumps(sample)))
                        self.db.execute("DELETE FROM temperature WHERE camera=? AND seq NOT IN (SELECT seq FROM temperature WHERE camera=? ORDER BY seq DESC LIMIT 2016)",(cid,cid))
                    self.cache[cid]["stored_at"]=time.monotonic()
                else:
                    self.cache[cid]["stored_at"]=old.get("stored_at",-1e9)
        except (CloudError,ValueError,OSError,TypeError,sqlite3.Error):
            with self.lock:
                # No stale reading or controls on a failed capability/status refresh.
                self.cache[cid]={"capabilities":{},"last":0,"temperature":None,"error":"Tuya telemetry unavailable; check project authorization"}

    def info(self,cid):
        with self.lock:
            item=self.cache.get(cid,{})
            configured=bool(self.project and cid in self.config)
            fresh=time.monotonic()-item.get("last",-1e9)<180
            caps=item.get("capabilities",{}) if fresh else {}
            controls=bool(configured and self.config[cid].get("allow_controls") and fresh)
            return {"configured":configured,"temperature":item.get("temperature") if fresh else None,
                    "temperature_candidates":caps.get("temperature_candidates",[]),
                    "ptz":caps.get("ptz",[]) if controls else [],
                    "zoom":caps.get("zoom",[]) if controls else [],
                    "night_vision":caps.get("night_vision",[]) if controls else [],
                    "error":(item.get("error") if item else "Waiting for project capability check") if configured else "Authorized Tuya project not configured"}

    def history(self,cid,limit=288):
        with self.lock:
            return [json.loads(row[0]) for row in self.db.execute("SELECT payload FROM temperature WHERE camera=? ORDER BY seq DESC LIMIT ?",(cid,min(2016,max(1,limit))))]

    def control(self,cid,action,value):
        dev=self.device(cid)
        info=self.info(cid)
        if action not in ("ptz","zoom","night_vision"):
            raise ValueError("Unsupported camera control")
        if not isinstance(value,str):
            raise ValueError("Invalid camera control")
        mapping,code,stop={
            "ptz":(DIRECTIONS,"ptz_control","ptz_stop"),
            "zoom":({"in":"1","out":"0"},"zoom_control","zoom_stop"),
            "night_vision":({"auto":"0","off":"1","on":"2"},"basic_nightvision",None)
        }[action]
        allowed=info[action]
        if not allowed or (value not in allowed and not (stop and value=="stop")):
            raise ValueError("Control has not been verified or enabled for this camera")
        with self.lock:
            lock=self.control_locks.setdefault(cid,threading.Lock())
        if not lock.acquire(blocking=False):
            raise CloudError("Another camera command is in progress")
        try:
            if value=="stop":
                self.project.commands(dev,[{"code":stop,"value":True}])
            elif stop:
                try:
                    self.project.commands(dev,[{"code":code,"value":mapping[value]}])
                    time.sleep(.4)
                finally:
                    # Stop even if the request timed out after reaching the device.
                    for attempt in range(2):
                        try:
                            self.project.commands(dev,[{"code":stop,"value":True}])
                            break
                        except CloudError:
                            if attempt:
                                raise CloudError("STOP not acknowledged; use the original camera app to stop movement") from None
            else:
                self.project.commands(dev,[{"code":code,"value":mapping[value]}])
        finally:
            lock.release()
        return {"accepted":True,"note":"Command acknowledged by cloud; actual movement requires hardware confirmation"}

    def start(self):
        if not self.project:
            return
        def work():
            while not self.stop_event.is_set():
                for cid in list(self.config):
                    if self.stop_event.is_set():break
                    if cid in self.cameras:
                        try:
                            self.refresh(cid)
                            if self.mqtt: self.mqtt.publish_temperature(cid,self.info(cid)["temperature"])
                        except Exception:LOG.warning("Telemetry unavailable for %s",cid)
                self.stop_event.wait(60)
        self.thread=threading.Thread(target=work,daemon=True,name="telemetry")
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread:self.thread.join(timeout=2)
