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
        self.assertEqual(thresholds["cry"], .20)
        self.assertEqual(thresholds["motion"], .018)
        self.assertEqual(thresholds["pixel_delta"], 14)
        self.assertEqual(thresholds["person"], .22)
        self.assertEqual(thresholds["person_image_size"], 960)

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
                    {"cry":{"confirm_windows":0}},
                    {"cry":{"max_gain":13}},
                    {"cry":{"min_rms_dbfs":-100}},
                    {"person":{"image_size":961}},
                    {"person":{"confidence":True}},
                    {"ntfy":{"enabled":True,"url":"http://notify.example/foo"}},
                    {"ntfy":{"enabled":True,"url":"https://notify.example/foo?token=x"}},
                    {"mqtt":{"enabled":True,"host":"http://broker.local"}}):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                e.settings(raw,["cam"],lambda _:"abcdefgh12345678")


    def test_custom_sensitivity(self):
        _, t, _, _ = e.settings({"motion":{"pixel_delta":12,"changed_fraction":.01},
                                "cry":{"max_gain":8,"confirm_windows":1,"min_rms_dbfs":-75},
                                "person":{"confidence":.15,"image_size":1280}}, ["cam"], lambda _: "")
        self.assertEqual((t["pixel_delta"],t["motion"],t["cry_max_gain"],t["cry_confirm_windows"],
                          t["cry_min_rms_dbfs"],t["person"],t["person_image_size"]),
                         (12,.01,8,1,-75,.15,1280))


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

    def test_subtle_motion(self):
        previous = bytes(e.WIDTH*e.HEIGHT)
        current = bytearray(previous)
        current[-300:] = bytes([15])*300
        self.assertEqual(e.motion_fraction(previous, current, 20), 0)
        self.assertGreater(e.motion_fraction(previous, current, 14), .018)

    def test_cry_windows_overlap_and_gate(self):
        stop = threading.Event()
        cam=SimpleNamespace(base="http://127.0.0.1:8765",cfg=SimpleNamespace(id="cam",codec="hevc"),stop=stop,
                            status=lambda:{"audio_ready":True,"audio_sample_rate":16000,"audio_channels":1})
        activity=Mock()
        _, t, _, _ = e.settings({},["cam"],lambda _: "")
        worker=e.ActivityWorker(cam,"cry",activity,t)
        halfsize=e.AUDIO_SAMPLES*2
        halves=[bytes([n])*halfsize for n in (1,2,3,4,5)]
        sequence=iter(halves)
        def read(proc,size,stop):
            self.assertEqual(size,halfsize)
            data=next(sequence,None)
            if data is None:
                stop.set()
            return data
        with patch("camera_events.CryModel") as model, patch("camera_events.subprocess.Popen") as popen, patch("camera_events.read_window",side_effect=read):
            popen.return_value.poll.return_value=0
            model.return_value.observe.side_effect=[(.9,{"audio_rms_dbfs":-80}),
                (.9,{"audio_rms_dbfs":-80}),(.5,{"audio_rms_dbfs":-40}),(.5,{"audio_rms_dbfs":-40})]
            worker.run()
            calls=model.return_value.observe.call_args_list
            self.assertEqual([c.args[0] for c in calls],[a+b for a,b in zip(halves,halves[1:])])
            self.assertEqual([c.args[2] for c in activity.update.call_args_list],[None,None,None,True])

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


    def test_audio_gain_and_silence_gate(self):
        try:
            import numpy as np
        except ImportError:
            self.skipTest("NumPy omitted from transport-only image")
        cls=e.CryModel.__new__(e.CryModel)
        cls.np=np
        cls.score=Mock(side_effect=lambda data: min(1, float(np.max(np.abs(np.frombuffer(data,dtype="<f4"))))*20))
        quiet=np.tile(np.array([-.005,.005],dtype="<f4"),e.AUDIO_SAMPLES//2).tobytes()
        score, m=cls.observe(quiet,6,-65)
        self.assertAlmostEqual(m["raw_score"],.1,places=4)
        self.assertAlmostEqual(score,.6,places=4)
        self.assertAlmostEqual(m["audio_rms_dbfs"],-46.02,places=1)
        self.assertAlmostEqual(m["gain_db"],20*math.log10(6),places=4)
        cls.score.reset_mock()
        score,m=cls.observe(bytes(e.AUDIO_SAMPLES*4),6,-65)
        self.assertEqual(score,0)
        self.assertEqual(m["gain_db"],0)
        cls.score.assert_called_once()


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

    def test_rolling_diagnostics_are_metadata_only_and_expire(self):
        with patch("camera_events.time.monotonic",return_value=100):
            self.activity.update("cam","cry",None,.42,status="warming_up",
                metrics={"audio_rms_dbfs":-38,"threshold":.2,"samples":b"private"})
        with patch("camera_events.time.monotonic",return_value=150):
            self.activity.update("cam","cry",False,.01,metrics={"audio_rms_dbfs":-70,"threshold":.2})
            state=next(s for s in self.activity.current("cam") if s["kind"]=="cry")
            self.assertEqual(state["metrics"]["peak_score_5m"],.42)
            self.assertEqual(state["metrics"]["peak_audio_rms_dbfs_5m"],-38)
            self.assertEqual(state["metrics"]["samples_5m"],2)
            self.assertNotIn("samples",self.db.recent("cam",2)[1]["metrics"])
            self.assertEqual(self.push.submit.call_count,0)
        with patch("camera_events.time.monotonic",return_value=451):
            state=next(s for s in self.activity.current("cam") if s["kind"]=="cry")
            self.assertNotIn("peak_score_5m",state["metrics"])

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
