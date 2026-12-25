import io
import math
import sqlite3
import tempfile
import threading
import unittest
import sys
import types
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import camera_events as e


class SettingsTests(unittest.TestCase):
    def test_defaults_disabled(self):
        flags, thresholds, mqtt, push = e.settings({}, ["cam"], lambda _: "secret")
        self.assertEqual(flags["cam"], {"motion":False,"cry":False})
        self.assertIsNone(mqtt)
        self.assertIsNone(push)
        self.assertEqual(thresholds["cry"], .45)

    def test_enabled(self):
        raw = {"cameras":{"cam":{"motion":True,"cry":True}},
               "mqtt":{"enabled":True,"host":"broker.local","username":"test","password_file":"pw"},
               "ntfy":{"enabled":True,"url":"https://notify.example/private-topic","token_file":"token","events":["cry"]}}
        flags, thresholds, mqtt, push = e.settings(raw,["cam"],lambda _:"abcdefgh12345678")
        self.assertEqual(flags["cam"],{"motion":True,"cry":True})
        self.assertEqual(mqtt["port"],8883)
        self.assertEqual(push["kinds"],{"cry"})
        self.assertEqual(push["cooldown"],120)

    def test_rejects(self):
        for raw in ({"cameras":{"other":{"motion":True}}},
                    {"cameras":{"cam":{"cry":"false"}}},
                    {"cry":{"confidence":float("nan")}},
                    {"ntfy":{"enabled":True,"url":"http://notify.example/foo"}},
                    {"ntfy":{"enabled":True,"url":"https://notify.example/foo?token=x"}},
                    {"mqtt":{"enabled":True,"host":"http://broker.local"}}):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                e.settings(raw,["cam"],lambda _:"abcdefgh12345678")


class AlgorithmTests(unittest.TestCase):
    def test_motion(self):
        empty = bytes(e.WIDTH*e.HEIGHT)
        full = bytes([255])*len(empty)
        self.assertEqual(e.motion_fraction(empty,empty,20),0.0)
        self.assertEqual(e.motion_fraction(empty,full,20),1.0)
        top = bytes([255])*(e.WIDTH*(e.HEIGHT//10)) + bytes(e.WIDTH*(e.HEIGHT-e.HEIGHT//10))
        self.assertEqual(e.motion_fraction(empty,top,20),0.0)
        with self.assertRaises(ValueError):
            e.motion_fraction(empty,b"short",20)

    def test_hysteresis(self):
        latch=e.Latch()
        self.assertIsNone(latch.feed(True))
        self.assertIs(latch.feed(True), True)
        self.assertIs(latch.feed(False),True)
        self.assertIs(latch.feed(False),True)
        self.assertIs(latch.feed(False),False)
        self.assertIs(latch.feed(True),False)
        self.assertIs(latch.feed(True),True)

    def test_workers_use_private_bridge_and_correct_audio_format(self):
        cam=SimpleNamespace(base="http://127.0.0.1:8765",cfg=SimpleNamespace(codec="hevc"),stop=threading.Event())
        w=e.ActivityWorker(cam,"cry",None,{})
        self.assertIsNone(w.command({"audio_ready":False}))
        cmd=w.command({"audio_ready":True,"audio_sample_rate":16000,"audio_channels":1})
        self.assertIn("http://127.0.0.1:8765/audio.pcm",cmd)
        self.assertIn("pcm_f32le",cmd)
        self.assertEqual(cmd[-1],"pipe:1")
        m=e.ActivityWorker(cam,"motion",None,{})
        self.assertIsNone(m.command({"ready":False}))
        self.assertIn("http://127.0.0.1:8765/video.hevc",m.command({"ready":True,"fps":25}))


class ModelContractTests(unittest.TestCase):
    def test_yamnet_mapping_and_tensor_shape(self):
        try:
            import numpy as np
        except ImportError:
            self.skipTest("NumPy omitted from transport-only image")
        with tempfile.TemporaryDirectory() as temp:
            model=Path(temp)/"model.tflite"
            labels=["sound "+str(i) for i in range(521)]
            labels[20]=e.LABEL
            with zipfile.ZipFile(model,"w") as z:
                z.writestr("yamnet_label_list.txt","\n".join(labels))
            interpreter=Mock()
            interpreter.get_input_details.return_value=[{"shape":[1,15600],"dtype":np.float32,"index":2}]
            interpreter.get_output_details.return_value=[{"shape":[1,521],"dtype":np.float32,"index":3}]
            out=np.zeros((1,521),dtype=np.float32)
            out[0,20]=.72
            interpreter.get_tensor.return_value=out
            module=types.ModuleType("ai_edge_litert.interpreter")
            module.Interpreter=Mock(return_value=interpreter)
            parent=types.ModuleType("ai_edge_litert")
            parent.interpreter=module
            with patch.dict(sys.modules,{"ai_edge_litert":parent,"ai_edge_litert.interpreter":module}):
                cls=e.CryModel(model)
                self.assertAlmostEqual(cls.score(bytes(15600*4)),.72,places=5)
                self.assertEqual(interpreter.set_tensor.call_args[0][1].shape,(1,15600))
                with self.assertRaises(ValueError):
                    cls.score(b"too short")


class ActivityTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/"events.sqlite"
        self.db=e.EventHistory(self.path)
        self.addCleanup(self.db.db.close)
        self.mqtt,self.push=Mock(),Mock()
        cams=[SimpleNamespace(id="cam",interval=15),SimpleNamespace(id="other",interval=0)]
        self.activity=e.Activity(cams,{"cam":{"motion":True,"cry":True},"other":{"motion":False,"cry":False}},
                                 self.db,self.mqtt,self.push)

    def test_rising_edges_staleness_and_disabled(self):
        self.activity.update("cam","motion",False,0)
        self.activity.update("cam","motion",True,.12)
        self.activity.update("cam","motion",True,.15)
        self.activity.update("other","motion",True,.15)
        self.assertEqual(len(self.db.recent("cam",100)),2)
        self.assertEqual(self.db.recent("other",100),[])
        self.push.submit.assert_called_once()
        self.activity.freshness[("cam","motion")]=0
        self.activity.expire()
        last=self.db.recent("cam",1)[0]
        self.assertIsNone(last["active"])
        self.assertEqual(last["status"],"stale")
        self.assertEqual(self.push.submit.call_count,1)

    def test_event_bound(self):
        for n in range(1002):
            self.db.append("cam", {"counter":n})
        self.db.append("other",{"counter":4})
        self.assertEqual(len(self.db.recent("cam",2000)),1000)
        self.assertEqual(self.db.recent("cam",1),[{"counter":1001}])
        self.assertEqual(self.db.recent("other",5),[{"counter":4}])

    def test_availability_payload(self):
        m=e.MQTT.__new__(e.MQTT)
        m.cfg={"instance":"rack","prefix":"homeassistant"}
        m.root="momcozy/rack"; m.available=m.root+"/availability"; m.client=Mock()
        event={"camera_id":"cam","kind":"cry","active":None}
        topic,payload=m.discovery(event)
        self.assertEqual(topic,"homeassistant/binary_sensor/momcozy_rack_cam_cry/config")
        self.assertEqual(payload["availability_mode"],"all")
        self.assertEqual(payload["device_class"],"sound")
        m.publish_state(event)
        m.client.publish.assert_called_once_with("momcozy/rack/cam/cry/availability","offline",qos=1,retain=True)
        m.client.publish.reset_mock()
        m.publish_state(event | {"active":True})
        self.assertEqual(m.client.publish.call_count,2)


class PushTests(unittest.TestCase):
    def test_cooldown_and_no_negative_alert(self):
        p=e.Push({"url":"https://notify.example/topic","token":"secret","kinds":{"cry"},"cooldown":60})
        base={"camera_id":"cam","kind":"cry"}
        p.submit(base|{"active":False})
        p.submit(base|{"active":None})
        p.submit(base|{"kind":"motion","active":True})
        self.assertTrue(p.queue.empty())
        p.submit(base|{"active":True})
        p.submit(base|{"active":True})
        self.assertEqual(p.queue.qsize(),1)
        p.submit(base|{"camera_id":"other","active":True})
        self.assertEqual(p.queue.qsize(),2)

    def test_payload_metadata_only(self):
        p=e.Push({"url":"https://notify.example/topic","token":"test_token", "kinds":{"cry"},"cooldown":60})
        with patch("camera_events.urllib.request.build_opener") as opener:
            opener.return_value.open.return_value.__enter__.return_value.status=200
            p.send({"camera_id":"cam","kind":"cry","active":True,"score":.7,"pcm":b"private"})
            req=opener.return_value.open.call_args[0][0]
            self.assertEqual(req.method,"POST")
            self.assertIn(b"Possible cry-like audio",req.data)
            self.assertNotIn(b"private",req.data)
            self.assertNotIn(b"test_token",req.data)


if __name__=="__main__":
    unittest.main()
