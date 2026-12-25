import io
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace, ModuleType
from unittest.mock import Mock, patch
import sys

from starlette.testclient import TestClient
import docker_service as app
import person_detection as p


class GeometryTests(unittest.TestCase):
    def test_validation(self):
        self.assertEqual(p.validate_region([0,.2,.8,1]),[0,.2,.8,1])
        self.assertIsNone(p.validate_region(None))
        for r in ([0,0,.05,.8],[.4,0,.2,1],[0,0,2,1],[0,0,float("nan"),1],[True,0,1,1],{},[1,2]):
            with self.subTest(r=r), self.assertRaises(ValueError):
                p.validate_region(r)

    def test_fusion_and_coordinates(self):
        items=[{"confidence":.7,"box_normalized":[.2,.2,.6,.7],"sources":["full"]},
               {"confidence":.8,"box_normalized":[.21,.21,.61,.71],"sources":["region"]},
               {"confidence":.5,"box_normalized":[.75,.2,.9,.6],"sources":["full"]}]
        out=p.fuse(items)
        self.assertEqual(len(out),2)
        self.assertEqual(out[0]["sources"],["full","region"])
        self.assertEqual(out[0]["confidence"],.8)

    def test_track_is_recent_only_after_miss_and_expires(self):
        tracker=p.RecentTracks(ttl=12)
        a={"box_normalized":[.1,.1,.4,.4]}
        self.assertEqual(tracker.observe([a],stamp=1),[])
        b={"box_normalized":[.12,.1,.42,.4]}
        self.assertEqual(tracker.observe([b],stamp=3),[])
        self.assertEqual(a["track_id"],b["track_id"])
        self.assertEqual(b["track_hits"],2)
        recent=tracker.observe([],stamp=6)
        self.assertEqual(recent[0]["seconds_since_seen"],3)
        self.assertEqual(tracker.observe([],stamp=16),[])
        other=p.RecentTracks()
        self.assertEqual(other.observe([],stamp=3),[])


class FrameTests(unittest.TestCase):
    def test_parser_split_and_multiple(self):
        a=b"\xff\xd8abc\xff\xd9"; b=b"\xff\xd8def\xff\xd9"
        parser=p.JpegParser()
        self.assertEqual(parser.feed(b"junk"+a[:4]),[])
        self.assertEqual(parser.feed(a[4:]+b[:1]),[a])
        self.assertEqual(parser.feed(b[1:]),[b])
        with self.assertRaises(ValueError):
            parser.feed(b"\xff\xd8"+b"x"*p.MAX_JPEG)

    def test_cache_freshness_and_clear(self):
        cache=p.FrameCache(SimpleNamespace())
        with patch("person_detection.time.monotonic",return_value=1):
            cache.publish(b"image")
        with patch("person_detection.time.monotonic",return_value=3):
            self.assertEqual(cache.latest(),b"image")
        with patch("person_detection.time.monotonic",return_value=6):
            self.assertIsNone(cache.latest())
        cache.clear()
        self.assertIsNone(cache.latest())

    def test_decoder_command_local_and_bounded(self):
        cam=SimpleNamespace(cfg=SimpleNamespace(codec="hevc"),base="http://127.0.0.1:8765")
        cmd=p.FrameCache(cam).command({"fps":25})
        self.assertIn("http://127.0.0.1:8765/video.hevc",cmd)
        self.assertIn("fps=2,scale='min(1280,iw)':-2",cmd)
        self.assertEqual(cmd[-1],"pipe:1")


class DetectorTests(unittest.TestCase):
    def test_region_pass_remaps_crop_box_and_merges(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("AI not installed")
        module=ModuleType("ultralytics")
        module.YOLO=Mock(); module.settings=Mock()
        model=module.YOLO.return_value
        model.names={0:"person"}
        def box(conf,xy):
            b=Mock()
            b.conf.cpu.return_value.tolist.return_value=[conf]
            b.xyxyn.cpu.return_value.tolist.return_value=[xy]
            return [SimpleNamespace(boxes=b)]
        model.predict.side_effect=[box(.6,[.3,.3,.5,.5]), box(.8,[.2,.2,.6,.6])]
        jpg=io.BytesIO();Image.new("RGB",(100,100)).save(jpg,format="JPEG")
        with patch.dict(sys.modules,{"ultralytics":module}):
            detector=p.Detector("/unused.onnx",.2,960)
            result=detector.infer(jpg.getvalue(),[.2,.2,.7,.7])
        self.assertEqual(result["person_count"],1)
        self.assertEqual(result["detections"][0]["box_normalized"],[.3,.3,.5,.5])
        self.assertEqual(result["detections"][0]["sources"],["full","region"])
        self.assertEqual(result["passes"],["full","region"])
        self.assertEqual(model.predict.call_args_list[1].kwargs["source"].size,(50,50))

    def test_contrast_fallback_only_when_needed(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("AI not installed")
        module=ModuleType("ultralytics")
        module.YOLO=Mock(); module.settings=Mock()
        model=module.YOLO.return_value
        model.names={0:"person"}
        model.predict.return_value=[SimpleNamespace(boxes=None)]
        jpg=io.BytesIO();Image.new("RGB",(100,100),(30,30,30)).save(jpg,format="JPEG")
        with patch.dict(sys.modules,{"ultralytics":module}):
            result=p.Detector("/unused.onnx").infer(jpg.getvalue())
        self.assertEqual(result["passes"],["full","contrast_full"])
        self.assertEqual(result["person_count"],0)


class RuntimeTests(unittest.TestCase):
    def test_cached_frame_used_only_with_fresh_bridge(self):
        runtime=app.CameraRuntime(app.Camera("cam","192.168.1.20",Path("/unused"),"hevc",2,8765))
        runtime.status=Mock(return_value={"ready":True})
        runtime.frame_cache.publish(b"frame")
        self.assertEqual(runtime.snapshot(),b"frame")
        runtime.status.return_value={"ready":False}
        with self.assertRaises(RuntimeError):
            runtime.snapshot()

    def test_recent_track_does_not_become_current_person_count(self):
        runtime=app.CameraRuntime(app.Camera("cam","192.168.1.20",Path("/unused"),"hevc",2,8765))
        runtime.status=Mock(return_value={"ready":True})
        runtime.snapshot=Mock(return_value=b"frame")
        detector=Mock()
        detector.available.return_value=True
        detector.infer.side_effect=[{"person_count":1,"detections":[{"confidence":.7,"box_normalized":[.1,.1,.4,.4]}]},
                                    {"person_count":0,"detections":[]}]
        first=runtime.detect(detector)
        second=runtime.detect(detector)
        self.assertEqual(first["person_count"],1)
        self.assertEqual(second["person_count"],0)
        self.assertEqual(len(second["recent_tracks"]),1)


class RegionTests(unittest.TestCase):
    def test_persistence_and_authentication(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"person-regions.json"
            store=p.Regions(path,["nursery"])
            token=b"a"*43
            camera=Mock()
            service=app.make_app({"nursery":camera},app.Detector("/unused"),token,8080,[],regions=store)
            headers={"Authorization":"Bearer "+token.decode()}
            route="/api/cameras/nursery/region"
            with TestClient(service,base_url="http://127.0.0.1:8080") as client:
                self.assertEqual(client.put(route,json={"region":[0,0,.5,.5]}).status_code,401)
                self.assertEqual(client.get(route,headers=headers).json(),{"region":None})
                self.assertEqual(client.put(route,headers=headers,json={"region":[0,0,.5,.5]}).status_code,200)
                self.assertEqual(client.put(route,headers=headers,json={"region":[0,0,.01,.5]}).status_code,400)
                self.assertEqual(client.put(route,headers=headers,content=b"x"*1025).status_code,413)
                self.assertEqual(client.put(route,headers=headers|{"Origin":"https://evil.example"},json={"region":None}).status_code,421)
                self.assertEqual(p.Regions(path,["nursery"]).get("nursery"),[0,0,.5,.5])
                self.assertEqual(path.stat().st_mode & 0o777,0o600)
                self.assertEqual(client.put(route,headers=headers,json={"region":None}).status_code,200)
                self.assertIsNone(p.Regions(path,["nursery"]).get("nursery"))
