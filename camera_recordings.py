"""Opt-in rolling video segments, continuous archives, and bounded event clips.

Recording is never enabled by default. Data stays inside /data; time from
FFmpeg segments is approximate because the bridge supplies separate raw inputs.
"""
from __future__ import annotations

from collections import deque
import datetime as dt
import json
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import threading
import time

from camera_media import private_dir, private_json, stamp, time_settings
from camera_streams import input_args

LOG = logging.getLogger("momcozy.recordings")
SEG_SECONDS = 10
MAX_WORKERS = 2
MAX_BYTES = 2 * 1024**3
PER_CAMERA_BYTES = 512 * 1024**2
MIN_FREE = 256 * 1024**2
MAX_CLIP = 96 * 1024**2
MAX_RECORDS = 500
RID = re.compile(r"[0-9a-f]{24}\Z")
SEG = re.compile(r"seg-\d{8}\.mp4\Z")
KIND = frozenset(("person","motion","cry"))
DEFAULT = {"mode":"off","audio":False,"events":["motion","cry"],"pre_seconds":20,
           "post_seconds":20,"retention_hours":24,"timelapse_retention_hours":0,"schedule":None,"verify":None}


def recording_settings(raw):
    if not isinstance(raw,dict) or set(raw)-set(DEFAULT):
        raise ValueError("Invalid recording settings")
    out=DEFAULT|raw
    if out["mode"] not in ("off","events","continuous") or type(out["audio"]) is not bool:
        raise ValueError("Invalid recording mode")
    if not isinstance(out["events"],list) or not out["events"] or not all(isinstance(v,str) and v in KIND for v in out["events"]):
        raise ValueError("Invalid event types")
    for k,lo,hi in (("pre_seconds",0,60),("post_seconds",10,120),("retention_hours",1,168),("timelapse_retention_hours",0,720)):
        if type(out[k]) is not int or not lo<=out[k]<=hi:
            raise ValueError("Recording settings outside supported limits")
    schedule=out["schedule"]
    if schedule is not None:
        if not isinstance(schedule,dict) or set(schedule)!={"utc_time","interval_seconds","duration_seconds","fps"} or not isinstance(schedule["utc_time"],str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d",schedule["utc_time"]):
            raise ValueError("Choose a daily UTC timelapse start")
        time_settings({k:v for k,v in schedule.items() if k!="utc_time"})
    verify=out["verify"]
    if verify is not None and (not isinstance(verify,dict) or set(verify)!={"profile","mode"} or not isinstance(verify["profile"],str) or not 1<=len(verify["profile"])<=64 or verify["mode"] not in ("metadata","vision")):
        raise ValueError("Choose a configured LLM verification profile")
    return out


class Recordings:
    def __init__(self, root, cameras, timelapses=None, llm=None):
        self.root=private_dir(root)
        self.cameras=cameras
        self.timelapses=timelapses
        self.llm=llm
        self.path=self.root/"settings.json"
        self.settings={}
        self.scheduled={}
        self.lock=threading.RLock()
        self.jobs={}
        self.pending={}
        self.latest_health={}
        self.records={}
        self.verification={}
        self.verify_event=threading.Event()
        self.verify_queue=deque(maxlen=16)
        self.last_verify={}
        self.stop_event=threading.Event()
        self.thread=None
        self.verify_thread=None
        if self.path.exists():
            raw=json.loads(self.path.read_text())
            self.settings={k:recording_settings(v) for k,v in raw.get("cameras",{}).items()}
            self.scheduled=raw.get("scheduled",{})
        for path in self.root.iterdir():
            if not RID.fullmatch(path.name) or not path.is_dir() or path.is_symlink():
                continue
            try:
                r=json.loads((path/"record.json").read_text())
                video=path/"video.mp4"
                if r["id"]==path.name and isinstance(r["camera_id"],str) and video.is_file() and not video.is_symlink():
                    r["bytes"]=video.stat().st_size
                    self.records[path.name]=r
            except (OSError,ValueError,KeyError,TypeError):
                pass
        # Explicitly disposable capture buffers, never archived clips.
        spool=self.root/"spool"
        if spool.exists():
            shutil.rmtree(spool)
        self.spool=private_dir(spool)

    def persisted(self):
        private_json(self.path,{"cameras":self.settings,"scheduled":self.scheduled})

    def config(self,cid):
        with self.lock:
            return dict(self.settings.get(cid,DEFAULT))

    def save(self,cid,raw):
        if cid not in self.cameras:
            raise ValueError("Unknown camera")
        options=recording_settings(raw)
        if options["verify"]:
            verify=options["verify"]
            info=self.llm.info(cid) if self.llm else {"profiles":[]}
            profile=next((p for p in info["profiles"] if p.get("id")==verify["profile"]),None)
            if profile is None or (verify["mode"]=="vision" and not profile.get("vision")):
                raise ValueError("LLM verification profile unavailable for camera")
        with self.lock:
            others=sum(1 for k,v in self.settings.items() if k!=cid and k in self.cameras and v["mode"]!="off")
            if options["mode"]!="off" and others>=MAX_WORKERS:
                raise ValueError("At most two recording cameras can be enabled")
            old=self.settings.get(cid)
            self.settings[cid]=options
            try:self.persisted()
            except OSError:
                if old is None:self.settings.pop(cid,None)
                else:self.settings[cid]=old
                raise
            return dict(options)

    def on_event(self,event):
        # Called while Activity owns its state lock; never performs I/O or LLM.
        cid=event.get("camera_id")
        if event.get("active") is not True or cid not in self.cameras:
            return
        with self.lock:
            cfg=self.settings.get(cid,DEFAULT)
            kind=event.get("kind")
            if kind not in cfg["events"]:
                return
            if cfg["mode"]=="events" and cid in self.jobs:
                now=time.time()
                old=self.pending.get(cid)
                # Merge nearby events, but bound the size of an individual clip.
                if old and now<old["end"] and now-old["trigger"]<120:
                    old["end"]=min(old["trigger"]+120,now+cfg["post_seconds"])
                    if kind not in old["kinds"]:old["kinds"].append(kind)
                elif old is None:
                    self.pending[cid]={"trigger":now,"start":now-cfg["pre_seconds"],
                                       "end":now+cfg["post_seconds"],"kinds":[kind]}
            if cfg["verify"] and time.monotonic()-self.last_verify.get(cid,-1e9)>=60 and len(self.verify_queue)<16:
                self.last_verify[cid]=time.monotonic()
                self.verify_queue.append((cid,cfg["verify"]))
                self.verify_event.set()

    def _verify_loop(self):
        while not self.stop_event.is_set():
            self.verify_event.wait(1)
            with self.lock:
                job=self.verify_queue.popleft() if self.verify_queue else None
                if not self.verify_queue:self.verify_event.clear()
            if not job:continue
            cid,opt=job
            # If the user disabled verification since the event, don't send.
            if self.config(cid)["verify"]!=opt:continue
            try:
                result=self.llm.analyze(cid,opt["profile"],opt["mode"],opt["mode"]=="vision")
                with self.lock:self.verification[cid]=result
            except Exception:
                pass # obey the existing LLM cooldown, no automatic retry

    def _usage(self):
        return sum(v.get("bytes",0) for v in self.records.values())

    def _reserve(self,cid,size):
        # Remove oldest completed recordings first, never live buffers.
        while self.records:
            mine=[v for v in self.records.values() if v["camera_id"]==cid]
            over_camera=sum(v["bytes"] for v in mine)+size>PER_CAMERA_BYTES
            if len(self.records)<MAX_RECORDS and self._usage()+size<=MAX_BYTES and not over_camera:
                break
            pool=mine if over_camera else list(self.records.values())
            if not pool:break
            self._delete(min(pool,key=lambda r:r["started_at"])["id"])
        return (size<=PER_CAMERA_BYTES and self._usage()+size<=MAX_BYTES and
                shutil.disk_usage(self.root).free >= MIN_FREE+size)

    def _archive(self,cid,files,kind,start,end,kinds):
        size=sum(p.stat().st_size for p in files)
        if not 0<size<=MAX_CLIP:return
        with self.lock:
            if not self._reserve(cid,size):
                return
            rid=secrets.token_hex(12)
            dest=private_dir(self.root/rid)
        try:
            if len(files)==1:
                shutil.copyfile(files[0],dest/"video.mp4")
            else:
                # Concat manifest paths are generated, constrained to the private spool.
                listing=dest/"concat.txt"
                listing.write_text("".join("file '"+str(p).replace("'","'\\''")+"'\n" for p in files))
                subprocess.run(["ffmpeg","-nostdin","-hide_banner","-loglevel","error","-xerror",
                                "-f","concat","-safe","0","-i",str(listing),"-c","copy",
                                "-movflags","+faststart",str(dest/"video.mp4")],
                               timeout=20,check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
                listing.unlink()
            video=dest/"video.mp4"
            if not 0<video.stat().st_size<=MAX_CLIP:
                raise RuntimeError("Invalid clip")
            video.chmod(0o600)
            result={"id":rid,"camera_id":cid,"kind":kind,"events":kinds,
                    "started_at":dt.datetime.fromtimestamp(start,dt.timezone.utc).isoformat(),
                    "ended_at":dt.datetime.fromtimestamp(end,dt.timezone.utc).isoformat(),
                    "bytes":video.stat().st_size}
            private_json(dest/"record.json",result)
            with self.lock:
                if not self._reserve(cid,result["bytes"]):
                    shutil.rmtree(dest);return
                self.records[rid]=result
        except (OSError,RuntimeError,subprocess.SubprocessError):
            shutil.rmtree(dest,ignore_errors=True)
            LOG.warning("Unable to archive a camera clip")

    def _capture(self,cid,stop,cfg):
        camera=self.cameras[cid]
        while not (stop.is_set() or self.stop_event.is_set()):
            work=None;proc=None;buffer=deque();seen=set()
            try:
                st=camera.status()
                if not st.get("ready") or (cfg["audio"] and not st.get("audio_ready")):
                    raise RuntimeError("Waiting for fresh camera media")
                if shutil.disk_usage(self.root).free<MIN_FREE:
                    raise RuntimeError("Recording paused: disk space")
                work=private_dir(self.spool/secrets.token_hex(12))
                cmd=input_args(camera,st,cfg["audio"])+[
                    "-f","segment","-segment_time",str(SEG_SECONDS),"-reset_timestamps","1",
                    "-segment_list",str(work/"segments.csv"),"-segment_list_size","16",
                    "-segment_format","mp4","-segment_format_options","movflags=+faststart",
                    str(work/"seg-%08d.mp4")]
                proc=subprocess.Popen(cmd,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
                start=time.monotonic()
                last_file=start
                while not (stop.is_set() or self.stop_event.is_set()) and proc.poll() is None and time.monotonic()-start<3600:
                    stop.wait(.8)
                    # The CSV is updated only for closed segments; incomplete files
                    # are never advertised or copied into an archive.
                    listing=work/"segments.csv"
                    if listing.exists():
                        for line in listing.read_text().splitlines():
                            name=line.split(",",1)[0]
                            if not SEG.fullmatch(name) or name in seen:continue
                            p=work/name
                            if not p.is_file():continue
                            seen.add(name);last_file=time.monotonic()
                            end=p.stat().st_mtime;begin=end-SEG_SECONDS
                            buffer.append((p,begin,end))
                            if cfg["mode"]=="continuous":
                                self._archive(cid,[p],"continuous",begin,end,[])
                    with self.lock:
                        event=self.pending.get(cid)
                        if event and buffer and buffer[-1][2]>=event["end"]:
                            event=self.pending.pop(cid)
                        else:event=None
                        current=self.pending.get(cid)
                        self.latest_health[cid]={"state":"recording" if buffer else "waiting",
                                                 "buffer_seconds":len(buffer)*SEG_SECONDS}
                    if event:
                        selected=[x for x in buffer if x[2]>=event["start"] and x[1]<=event["end"]]
                        if selected:
                            self._archive(cid,[x[0] for x in selected],"event",selected[0][1],selected[-1][2],event["kinds"])
                    cutoff=time.time()-max(30,cfg["pre_seconds"]+SEG_SECONDS*2)
                    if current:cutoff=min(cutoff,current["start"]-SEG_SECONDS)
                    while buffer and (buffer[0][2]<cutoff or len(buffer)>22):
                        buffer.popleft()[0].unlink(missing_ok=True)
                    if (time.monotonic()-last_file>45 or shutil.disk_usage(self.root).free<MIN_FREE or
                        sum(p.stat().st_size for p in work.glob("*.mp4"))>MAX_CLIP*2):
                        break
            except (OSError,ValueError,RuntimeError,subprocess.SubprocessError):
                with self.lock:self.latest_health[cid]={"state":"waiting","buffer_seconds":0}
            finally:
                if proc is not None and proc.poll() is None:
                    proc.terminate()
                    try:proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        proc.kill();proc.wait()
                if work is not None:shutil.rmtree(work,ignore_errors=True)
                with self.lock:self.pending.pop(cid,None)
            stop.wait(3)
        with self.lock:self.latest_health[cid]={"state":"off","buffer_seconds":0}

    def _schedule(self):
        if not self.timelapses:return
        now=dt.datetime.now(dt.timezone.utc)
        today=now.date().isoformat()
        minute=now.strftime("%H:%M")
        for cid in list(self.cameras):
            cfg=self.config(cid)
            plan=cfg["schedule"]
            if not plan or plan["utc_time"]!=minute:continue
            with self.lock:
                if self.scheduled.get(cid)==today:continue
                self.scheduled[cid]=today
                self.persisted()
            try:self.timelapses.start(cid,{k:v for k,v in plan.items() if k!="utc_time"})
            except (ValueError,OSError):LOG.warning("Scheduled timelapse could not start for %s",cid)

    def maintenance(self):
        with self.lock:
            now=time.time()
            for rid,v in list(self.records.items()):
                ended=dt.datetime.fromisoformat(v["ended_at"]).timestamp()
                if now-ended>self.config(v["camera_id"])["retention_hours"]*3600:
                    self._delete(rid)

        if self.timelapses:
            for cid in list(self.cameras):
                hours=self.config(cid)["timelapse_retention_hours"]
                if not hours:continue
                for record in self.timelapses.list(cid):
                    if record["state"] not in ("complete","failed","interrupted") or not record.get("ended_at"):continue
                    if now-dt.datetime.fromisoformat(record["ended_at"]).timestamp()>hours*3600:
                        try:self.timelapses.delete(cid,record["id"])
                        except (OSError,ValueError):pass

    def start(self):
        def loop():
            while not self.stop_event.is_set():
                try:
                    for cid,camera in list(self.cameras.items()):
                        cfg=self.config(cid)
                        job=self.jobs.get(cid)
                        if job and (job[2]!=cfg or not job[1].is_alive()):
                            job[0].set()
                            if not job[1].is_alive():self.jobs.pop(cid,None)
                        elif not job and cfg["mode"]!="off" and len(self.jobs)<MAX_WORKERS:
                            stop=threading.Event()
                            t=threading.Thread(target=self._capture,args=(cid,stop,cfg),daemon=True)
                            self.jobs[cid]=(stop,t,cfg);t.start()
                    self._schedule()
                    self.maintenance()
                except Exception:
                    LOG.warning("Recording maintenance unavailable")
                self.stop_event.wait(2)
        self.thread=threading.Thread(target=loop,daemon=True,name="recordings")
        self.thread.start()
        self.verify_thread=threading.Thread(target=self._verify_loop,daemon=True,name="event-verification")
        self.verify_thread.start()

    def list(self,cid):
        with self.lock:
            return sorted((dict(v) for v in self.records.values() if v["camera_id"]==cid),key=lambda v:v["started_at"],reverse=True)

    def info(self,cid):
        with self.lock:
            return {"settings":self.config(cid),"health":self.latest_health.get(cid,{"state":"off","buffer_seconds":0}),
                    "clips":self.list(cid),"verification":self.verification.get(cid)}

    def _get(self,cid,rid):
        r=self.records.get(rid)
        if not RID.fullmatch(rid) or not r or r["camera_id"]!=cid:
            raise ValueError("Unknown recording")
        return self.root/rid/"video.mp4"

    def video(self,cid,rid):
        with self.lock:return self._get(cid,rid)

    def _delete(self,rid):
        shutil.rmtree(self.root/rid)
        self.records.pop(rid,None)

    def delete(self,cid,rid):
        with self.lock:
            self._get(cid,rid)
            self._delete(rid)

    def stop(self):
        self.stop_event.set();self.verify_event.set()
        if self.thread:self.thread.join(timeout=3)
        for stop,t,_ in list(self.jobs.values()):stop.set()
        for _,t,_ in list(self.jobs.values()):t.join(timeout=3)
