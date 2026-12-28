import shutil
import subprocess
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from starlette.testclient import TestClient

import docker_service as d
from camera_mobile import MobileStreams, IDLE_SECONDS
from camera_streams import LiveStreams


class MobileTests(unittest.TestCase):
    def setUp(self):
        self.cam = Mock()
        self.cam.cfg = SimpleNamespace(id="nursery")
        self.cam.status.return_value = {"ready": True, "audio_ready": True}
        self.shared = LiveStreams()
        self.mobile = MobileStreams(self.shared)
        self.addCleanup(self.mobile.close)

    @patch("camera_mobile.input_args", return_value=["ffmpeg"])
    @patch("camera_mobile.subprocess.Popen")
    def test_ticket_scope_expiry_and_limit(self, popen, _):
        popen.return_value.poll.return_value = None
        token = self.mobile.create(self.cam, False)["ticket"]
        s = self.mobile.sessions[token]
        self.assertEqual(len(token),64)
        with self.assertRaises(RuntimeError):
            self.mobile.create(self.cam, False)
        self.assertEqual(self.mobile.media(token,"../../etc/passwd",{}).status_code,404)
        self.assertEqual(self.mobile.media("b"*64,"index.m3u8",{}).status_code,404)
        self.assertEqual(self.mobile.media(token,"index.m3u8",{}).status_code,503)
        path=Path(s.root.name)
        (path/"index.m3u8").write_text("#EXTM3U\nseg000000000.ts\n")
        (path/"seg000000000.ts").write_bytes(b"test")
        self.assertEqual(self.mobile.media(token,"seg000000000.ts",{}).body,b"test")
        s.touched = time.monotonic()-IDLE_SECONDS-1
        self.assertEqual(self.mobile.media(token,"index.m3u8",{}).status_code,404)
        self.mobile.reap()
        self.assertFalse(self.shared.active)
        self.assertFalse(path.exists())

    @patch("camera_mobile.input_args", return_value=["ffmpeg"])
    @patch("camera_mobile.subprocess.Popen")
    def test_authenticated_issuance_and_bearer_isolation(self,popen,_):
        popen.return_value.poll.return_value=None
        token=b"a"*43
        app=d.make_app({"nursery":self.cam},Mock(),token,8080,[])
        auth={"Authorization":"Bearer "+token.decode()}
        with TestClient(app,base_url="http://127.0.0.1:8080") as c:
            url="/api/mobile/live/nursery"
            self.assertEqual(c.post(url,json={"audio":False}).status_code,401)
            self.assertEqual(c.post(url,headers=auth,json={"audio":"yes"}).status_code,503)
            r=c.post(url,headers=auth,json={"audio":False})
            self.assertEqual(r.status_code,201)
            ticket=r.json()["ticket"]
            path=r.json()["path"]
            self.assertEqual(c.get(path).status_code,503)
            self.assertEqual(c.get(path,headers={"Host":"evil.example"}).status_code,421)
            self.assertEqual(c.get("/api/cameras",headers={"Authorization":"Bearer "+ticket}).status_code,401)
            self.assertEqual(c.delete("/api/mobile/live/"+ticket).status_code,401)
            self.assertEqual(c.delete("/api/mobile/live/"+ticket,headers=auth).status_code,200)
            self.assertEqual(c.get(path).status_code,404)
            self.assertFalse(app.live_streams.active)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"),"FFmpeg required")
    def test_synthetic_hls(self):
        args=["ffmpeg","-nostdin","-hide_banner","-loglevel","error","-re","-f","lavfi",
              "-i","testsrc2=size=160x90:rate=10","-c:v","libx264","-threads","1","-preset","ultrafast",
              "-tune","zerolatency","-pix_fmt","yuv420p","-g","10","-keyint_min","10","-sc_threshold","0","-an"]
        with patch("camera_mobile.input_args", return_value=args):
            t=self.mobile.create(self.cam,False)["ticket"]
        session=self.mobile.sessions[t]
        root=Path(session.root.name)
        deadline=time.monotonic()+15
        try:
            while time.monotonic()<deadline:
                m=self.mobile.media(t,"index.m3u8",{})
                if m.status_code==200 and b"#EXTINF:" in m.body:
                    break
                time.sleep(.2)
            else:
                self.fail("Synthetic HLS did not publish a playlist")
            names=[line for line in m.body.decode().splitlines() if line and not line.startswith("#")]
            self.assertTrue(names)
            self.assertTrue(all(n.startswith("seg") and n.endswith(".ts") and "/" not in n for n in names))
            self.assertEqual(self.mobile.media(t,names[0],{}).status_code,200)
            out=subprocess.check_output(["ffprobe","-v","error","-show_entries","stream=codec_name","-of","csv=p=0",str(root/names[0])],timeout=5)
            self.assertIn(b"h264",out)
        finally:
            self.mobile.cancel(t)
        self.assertFalse(root.exists())
