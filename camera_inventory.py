"""Restart-applied camera configuration overlays; credentials remain untouched."""
import dataclasses
import json
import re
import threading
from pathlib import Path
from camera_media import private_json, private_ipv4
from camera_events import bounded_number, bounded_int


class Inventory:
    def __init__(self,path,configs,flags,thresholds):
        self.path=Path(path)
        self.base={c.id:c for c in configs}
        self.flags=flags
        self.defaults=thresholds
        self.lock=threading.RLock()
        self.overrides={}
        if self.path.exists():
            if self.path.is_symlink() or self.path.stat().st_mode & 0o077:
                raise ValueError("Invalid inventory permissions")
            raw=json.loads(self.path.read_text())
            if not isinstance(raw,dict):raise ValueError("Invalid inventory")
            self.overrides={cid:self.normalize(cid,v) for cid,v in raw.items() if cid in self.base}
        self.validate(self.overrides)
        self.applied={cid:self.entry(cid) for cid in self.base}

    def normalize(self,cid,raw):
        if cid not in self.base or not isinstance(raw,dict) or set(raw)-{"enabled","label","ip","interval","motion","cry","person_confidence","motion_threshold","cry_confidence"}:
            raise ValueError("Invalid camera settings")
        for k in ("enabled","motion","cry"):
            if k in raw and type(raw[k]) is not bool:raise ValueError("Invalid flag")
        if "label" in raw and (not isinstance(raw["label"],str) or len(raw["label"])>60 or any(ord(c)<32 for c in raw["label"])):
            raise ValueError("Invalid label")
        if "ip" in raw:private_ipv4(raw["ip"])
        if "interval" in raw:bounded_int(raw["interval"],0,3600)
        for k,lo,hi in (("person_confidence",.05,.9),("motion_threshold",.005,.5),("cry_confidence",.05,.99)):
            if k in raw:bounded_number(raw[k],lo,hi)
        return dict(raw)

    def entry(self,cid,overrides=None):
        c=self.base[cid]; flags=self.flags[cid]
        v={"enabled":True,"label":cid,"ip":c.ip,"interval":c.interval,
           "motion":flags["motion"],"cry":flags["cry"],
           "person_confidence":self.defaults["person"],"motion_threshold":self.defaults["motion"],
           "cry_confidence":self.defaults["cry"]}
        return v|(self.overrides if overrides is None else overrides).get(cid,{})

    def validate(self,overrides):
        ips=[self.entry(cid,overrides)["ip"] for cid in self.base]
        if len(ips)!=len(set(ips)):raise ValueError("Duplicate camera address")

    def info(self):
        with self.lock:
            return [{"id":cid,**self.entry(cid),"restart_required":self.entry(cid)!=self.applied.get(cid)} for cid in self.base]

    def save(self,cid,raw):
        with self.lock:
            new=self.entry(cid)|self.normalize(cid,raw)
            proposed=self.overrides|{cid:new}
            self.validate(proposed)
            private_json(self.path,proposed)
            self.overrides=proposed
            return {"id":cid,**new,"restart_required":new!=self.applied[cid]}

    def configs(self,include_disabled=False):
        return [dataclasses.replace(c,ip=v["ip"],interval=v["interval"],motion=v["motion"],cry=v["cry"],label=v["label"])
                for cid,c in self.base.items() for v in [self.applied[cid]] if include_disabled or v["enabled"]]

    def all_configs(self):
        # Reserve pending addresses as well as active addresses on enrollment.
        return [dataclasses.replace(c,ip=self.entry(cid)["ip"]) for cid,c in self.base.items()]

    def register(self,cfg):
        with self.lock:
            self.base[cfg.id]=cfg
            self.flags[cfg.id]={"motion":cfg.motion,"cry":cfg.cry}
            self.applied[cfg.id]=self.entry(cfg.id)

    def thresholds(self,cid):
        v=self.applied[cid]
        return self.defaults|{"person":v["person_confidence"],"motion":v["motion_threshold"],"cry":v["cry_confidence"]}
