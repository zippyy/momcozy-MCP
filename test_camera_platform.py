import asyncio
import json
import http.server
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from starlette.testclient import TestClient
from camera_inventory import Inventory
from camera_media import private_json
from camera_recordings import Recordings, recording_settings
from camera_streams import LiveStreams, input_args
from camera_telemetry import Telemetry, capability, reading, CloudError
import docker_service as d

SPEC = {"status":[{"code":"temp_current","type":"Integer","values":json.dumps({"unit":"℃","scale":1,"min":-500,"max":1000})}],
        "functions":[{"code":"ptz_control","type":"Enum","values":'{"range":["0","2","4","6"]}'},
                     {"code":"ptz_stop","type":"Boolean","values":"{}"}]}


class PlatformTests(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory();self.addCleanup(t.cleanup)
        self.root=Path(t.name)
        cred=self.root/"camera.json"
        private_json(cred,{"device_id":"owned-test-camera","local_key":"0"*16,"p2p_password":"test","uid":"test"})
        self.cfg=d.Camera("nursery","192.168.1.21",cred,"hevc",5,8765)
        self.cam=d.CameraRuntime(self.cfg)
        self.cams={"nursery":self.cam}

    def test_capabilities_and_units(self):
        caps=capability(SPEC)
        self.assertEqual(caps["ptz"],["up","right","down","left"])
        self.assertEqual(reading(caps["temperature"],[{"code":"temp_current","value":235}])["fahrenheit"],74.3)
        self.assertIsNone(reading(caps["temperature"],[{"code":"temp_current","value":99999}]))
        self.assertEqual(capability({"functions":SPEC["functions"][:1]})["ptz"],[])
        self.assertIsNone(capability({"status":[{"code":"temp_current","type":"Integer","values":"{}"}]})["temperature"])

    def test_telemetry_reads_and_stop(self):
        proj=Mock();proj.specification.return_value=SPEC;proj.status.return_value=[{"code":"temp_current","value":235}]
        t=Telemetry(self.root,self.cams,{"cameras":{"nursery":{"allow_controls":True}}},proj)
        self.addCleanup(t.db.close)
        self.assertEqual(t.info("nursery")["ptz"],[])
        t.refresh("nursery")
        self.assertEqual(t.info("nursery")["temperature"]["celsius"],23.5)
        self.assertEqual(len(t.history("nursery")),1)
        with patch("camera_telemetry.time.sleep"):
            t.control("nursery","ptz","left")
        self.assertEqual(proj.commands.call_args_list[0].args[1],[{"code":"ptz_control","value":"6"}])
        self.assertEqual(proj.commands.call_args_list[-1].args[1],[{"code":"ptz_stop","value":True}])
        proj.commands.reset_mock();proj.commands.side_effect=[CloudError("timed out"),None]
        with self.assertRaises(CloudError):t.control("nursery","ptz","up")
        self.assertEqual(proj.commands.call_args_list[-1].args[1],[{"code":"ptz_stop","value":True}])
        proj.status.side_effect=CloudError("offline")
        t.refresh("nursery");self.assertIsNone(t.info("nursery")["temperature"]);self.assertEqual(t.info("nursery")["ptz"],[])

    def test_inventory_persistent_restart(self):
        flags={"nursery":{"motion":True,"cry":True}}
        defaults={"motion":.018,"cry":.2,"person":.22}
        p=self.root/"overrides.json";i=Inventory(p,[self.cfg],flags,defaults)
        self.assertTrue(i.save("nursery",{"enabled":False,"label":"Travel camera","person_confidence":.15})["restart_required"])
        self.assertEqual(len(i.configs()),1)
        i=Inventory(p,[self.cfg],flags,defaults)
        self.assertEqual(i.configs(),[])
        self.assertEqual(i.info()[0]["label"],"Travel camera")
        self.assertEqual(i.thresholds("nursery")["person"],.15)
        with self.assertRaises(ValueError):i.save("nursery",{"ip":"8.8.8.8"})

    def test_recording_settings_and_events(self):
        r=Recordings(self.root/"rec",self.cams)
        self.assertEqual(r.config("nursery")["mode"],"off")
        with self.assertRaises(ValueError):r.save("nursery",{"audio":"true"})
        with self.assertRaises(ValueError):r.save("nursery",{"verify":{"profile":"absent","mode":"vision"}})
        r.save("nursery",{"mode":"events","pre_seconds":20,"post_seconds":30})
        r.jobs["nursery"]=None
        r.on_event({"camera_id":"nursery","kind":"motion","active":True})
        self.assertEqual(r.pending["nursery"]["kinds"],["motion"])
        self.assertAlmostEqual(r.pending["nursery"]["end"]-r.pending["nursery"]["start"],50)
        self.assertEqual(Recordings(self.root/"rec",self.cams).config("nursery")["mode"],"events")

    def test_admin_and_public_assets(self):
        rec=Recordings(self.root/"rec",self.cams)
        token=b"a"*43
        app=d.make_app(self.cams,Mock(),token,8080,[],recordings=rec)
        headers={"Authorization":"Bearer "+token.decode()}
        with TestClient(app,base_url="http://127.0.0.1:8080") as c:
            path="/api/platform/cameras/nursery/recordings"
            self.assertEqual(c.get(path).status_code,401)
            self.assertEqual(c.put(path,headers=headers,json={"mode":"continuous"}).status_code,403)
            self.assertEqual(c.get(path,headers=headers).json()["settings"]["mode"],"off")
            self.assertEqual(c.post("/api/platform/cameras/nursery/control",headers=headers,json={"action":"ptz","value":"up"}).status_code,403)
            self.assertEqual(c.get("/platform.js").status_code,200)
            self.assertEqual(c.get("/manifest.webmanifest").status_code,200)
            self.assertEqual(c.get("/app-icon.png").status_code,200)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"),"FFmpeg needed")
    def test_synthetic_mp4_and_recording_archive(self):
        # No camera footage, network credentials or external services.
        raw=self.root/"sample.h264"
        subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","testsrc2=size=320x180:rate=25","-t","2","-c:v","libx264","-threads","1","-f","h264",str(raw)],check=True,timeout=20)
        self.cam.cfg=d.dataclasses.replace(self.cfg,codec="h264")
        args=input_args(self.cam,{"fps":25})
        # Replace only the transport input with a generated local stream.
        index=args.index("-i");args[index+1]=str(raw)
        # HTTP-specific rw_timeout is not needed for files.
        for _ in range(args.count("-rw_timeout")):
            at=args.index("-rw_timeout");del args[at:at+2]
        video=self.root/"fragment.mp4"
        subprocess.run(args+["-movflags","+frag_keyframe+empty_moov+default_base_moof","-f","mp4",str(video)],check=True,timeout=30)
        meta=json.loads(subprocess.check_output(["ffprobe","-v","error","-show_entries","stream=codec_name,extradata","-show_data","-of","json",str(video)]))
        self.assertEqual(meta["streams"][0]["codec_name"],"h264")
        self.assertIn("0142 c01f",meta["streams"][0]["extradata"])
        r=Recordings(self.root/"rec",self.cams)
        r._archive("nursery",[video],"event",time.time()-2,time.time(),["motion"])
        clip,=r.list("nursery")
        self.assertTrue(r.video("nursery",clip["id"]).is_file())
        with self.assertRaises(ValueError):r.video("other",clip["id"])
        r.delete("nursery",clip["id"]);self.assertEqual(r.list("nursery"),[])
