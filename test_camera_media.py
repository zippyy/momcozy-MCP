"""Tests for private, incremental enrollment, live JPEGs, and opt-in recordings."""
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PIL import Image
from starlette.testclient import TestClient
from camera_media import Timelapses, Discovery, time_settings, validate_credentials, private_json, private_dir
import docker_service as d
from vpn_panel import VPNPanel

KEYS = {"device_id": "owned-test-device", "local_key": "a"*16, "p2p_password": "private-test-p2p", "uid": "account"}


class EnrollmentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config = private_dir(self.root/"config")
        self.data = private_dir(self.root/"data")
        self.cameras = {}
        self.enrollment = d.Enrollment(self.data/"enrolled", self.cameras, 8080,
                                       lambda cfg: self.cameras.update({cfg.id:d.CameraRuntime(cfg)}))
        private_json(self.config/"cameras.json", {"cameras":[]})
        self.raw = {"id":"bedroom", "ip":"192.168.1.57", "codec":"hevc", "detection_interval":5,
                    "motion":True, "cry":False, "credentials":KEYS.copy(), "route":"auto"}

    def test_incremental_import_and_restart(self):
        result = self.enrollment.add(self.raw)
        self.assertEqual(result["camera_id"], "bedroom")
        self.assertEqual(set(self.cameras), {"bedroom"})
        self.assertNotIn(KEYS["p2p_password"], json.dumps(result))
        path = self.data/"enrolled"/"bedroom.json"
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual((self.config/"cameras.json").read_text(), '{\n  "cameras": []\n}')
        cams = d.read_config(self.config, self.data/"enrolled")
        self.assertEqual(cams[0].id,"bedroom")
        self.assertTrue(cams[0].managed and cams[0].motion)
        self.assertEqual(cams[0].port,result["bridge_port"])
        # A second device doesn't replace the first runtime or the view of the cameras dict.
        first=self.cameras["bedroom"]
        self.enrollment.add(self.raw | {"id":"nursery","ip":"192.168.2.25",
                                         "credentials":KEYS | {"device_id":"another"}})
        self.assertIs(first,self.cameras["bedroom"])
        self.assertEqual(len(d.read_config(self.config,self.data/"enrolled")),2)

    def test_duplicate_and_invalid(self):
        self.enrollment.add(self.raw)
        for p in [self.raw, self.raw | {"id":"second","ip":"192.168.1.58"},
                  self.raw | {"id":"second","ip":"8.8.8.8"},
                  self.raw | {"id":"../evil"},
                  self.raw | {"id":"second","credentials":KEYS | {"local_key":"bad"}},
                  self.raw | {"id":"second","ip":"192.168.1.58","motion":1}]:
            with self.assertRaises(ValueError):
                self.enrollment.add(p)
        self.assertEqual(len(list((self.data/"enrolled").glob("*.json"))),1)

    def test_endpoint_auth_and_live(self):
        token=b"x"*43
        vpn=VPNPanel(self.data,8080,cameras=self.cameras)
        self.assertIs(vpn.camera_routes.cameras,self.cameras)
        app=d.make_app(self.cameras,d.Detector("/nonexistent"),token,8080,[],vpn=vpn,enrollment=self.enrollment)
        auth={"Authorization":"Bearer "+token.decode()}
        admin=auth | {"X-Momcozy-VPN-Admin":vpn.admin_token.decode()}
        with TestClient(app,base_url="http://127.0.0.1:8080") as c:
            path="/api/enrollment/add"
            self.assertEqual(c.post(path,json=self.raw).status_code,401)
            self.assertEqual(c.post(path,headers=auth,json=self.raw).status_code,403)
            self.assertEqual(c.post(path,headers=admin|{"Origin":"https://evil.example"},json=self.raw).status_code,421)
            r=c.post(path,headers=admin,json=self.raw)
            self.assertEqual(r.status_code,201,r.text)
            self.assertNotIn(KEYS["p2p_password"],r.text)
            self.assertEqual(len(c.get("/api/cameras",headers=auth).json()),1)
            frame="/api/cameras/bedroom/live-frame"
            self.assertEqual(c.get(frame).status_code,401)
            camera=self.cameras["bedroom"]
            camera.frame_cache=Mock()
            camera.frame_cache.latest.return_value=None
            self.assertEqual(c.get(frame,headers=auth).status_code,503)
            camera.frame_cache.latest.return_value=b"\xff\xd8\xff\xd9"
            self.assertEqual(c.get(frame,headers=auth).headers["content-type"],"image/jpeg")
            camera.frame_cache.ensure.assert_called_with(live=True)

    def test_discovery_scope(self):
        scan=Discovery()
        with patch.object(scan,"probe",side_effect=lambda ip: ip if ip.endswith(".2") else None) as probe:
            self.assertEqual(scan.scan("192.168.1.0/30"),["192.168.1.2"])
            self.assertEqual(probe.call_count,2)
        for bad in ("192.168.0.0/16","8.8.8.0/24","127.0.0.0/24","192.168.1.1/24"):
            with self.assertRaises(ValueError):scan.scan(bad)


class TimelapseTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        jpg=io.BytesIO()
        Image.new("RGB",(320,180),"blue").save(jpg,format="JPEG")
        self.jpg=jpg.getvalue()
        c=Mock()
        c.snapshot.return_value=self.jpg
        self.cameras={"bedroom":c}
        self.media=Timelapses(self.root/"timelapses",self.cameras)
        self.addCleanup(self.media.stop)
        self.options={"interval_seconds":5,"duration_seconds":60,"fps":15}

    def wait(self,rid,state):
        for _ in range(150):
            result=next(r for r in self.media.list("bedroom") if r["id"]==rid)
            if result["state"]==state:return result
            if result["state"] in ("failed","interrupted"):self.fail(str(result))
            time.sleep(.05)
        self.fail("Recording did not reach state: "+state)

    def test_valid_limits(self):
        self.assertEqual(time_settings(self.options),self.options)
        for invalid in ({"fps":0},{"interval_seconds":1},{"duration_seconds":86400},{"fps":True}):
            with self.assertRaises(ValueError):time_settings(self.options|invalid)
        self.assertEqual(self.media.list("bedroom"),[])
        self.cameras["bedroom"].snapshot.assert_not_called()

    @unittest.skipUnless(shutil.which("ffmpeg"),"FFmpeg required")
    def test_capture_finish_encode_persist_delete(self):
        record=self.media.start("bedroom",self.options)
        rid=record["id"]
        for _ in range(50):
            if self.media.list("bedroom")[0]["frames"]:break
            time.sleep(.05)
        self.media.finish("bedroom",rid)
        result=self.wait(rid,"complete")
        self.assertGreater(result["frames"],0)
        self.assertGreater(result["bytes"],0)
        video=self.media.video("bedroom",rid)
        self.assertFalse((video.parent/"frames").exists())
        self.assertEqual(video.stat().st_mode&0o777,0o600)
        if shutil.which("ffprobe"):
            out=subprocess.check_output(["ffprobe","-v","error","-select_streams","v:0","-show_entries","stream=codec_name","-of","default=nw=1",str(video)])
            self.assertIn(b"h264",out)
        restored=Timelapses(self.root/"timelapses",self.cameras)
        self.assertEqual(restored.list("bedroom")[0]["state"],"complete")
        with self.assertRaises(ValueError):restored.video("other",rid)
        restored.delete("bedroom",rid)
        self.assertEqual(restored.list("bedroom"),[])

    def test_interrupted_cleanup(self):
        rid="f"*24;folder=private_dir(self.media.root/rid)
        frames=private_dir(folder/"frames");(frames/"000000.jpg").write_bytes(self.jpg)
        private_json(folder/"record.json",dict(id=rid,camera_id="bedroom",state="recording",started_at="2026-01-01"))
        restored=Timelapses(self.media.root,self.cameras)
        self.assertEqual(restored.list("bedroom")[0]["state"],"interrupted")
        self.assertFalse(frames.exists())

    def test_recording_api_auth(self):
        token=b"x"*43
        vpn=VPNPanel(self.root,8080,cameras=self.cameras)
        app=d.make_app(self.cameras,d.Detector("/missing"),token,8080,[],vpn=vpn,timelapses=self.media)
        auth={"Authorization":"Bearer "+token.decode()}
        admin=auth|{"X-Momcozy-VPN-Admin":vpn.admin_token.decode()}
        with TestClient(app,base_url="http://127.0.0.1:8080") as c:
            path="/api/cameras/bedroom/timelapses"
            self.assertEqual(c.get(path).status_code,401)
            self.assertEqual(c.get(path,headers=auth).json(),[])
            self.assertEqual(c.post(path,headers=auth,json=self.options).status_code,403)
            self.assertEqual(c.post(path,headers=admin,json=self.options|{"fps":0}).status_code,400)
            with patch.object(self.media,"start",return_value={"id":"test","state":"recording"}) as start:
                self.assertEqual(c.post(path,headers=admin,json=self.options).status_code,201)
                start.assert_called_once_with("bedroom",self.options)
            self.assertEqual(c.get(path+"/"+"1"*24+"/video",headers=auth).status_code,400)
            self.assertEqual(c.delete(path+"/"+"1"*24,headers=auth).status_code,403)


if __name__=="__main__":
    unittest.main()
