import unittest
from unittest.mock import patch
import local_mcp as m

class TestMCP(unittest.TestCase):
    def test_unavailable(self):
        with patch.object(m, "bridge_status", side_effect=RuntimeError("unavailable")):
            self.assertEqual(m.get_local_camera_status(), {"error":"unavailable"})
    def test_snapshot_idle(self):
        with patch.object(m, "bridge_status", return_value={"connected":False}):
            with self.assertRaises(RuntimeError):
                m.snapshot()
    def test_snapshot_jpeg(self):
        with patch.object(m, "bridge_status", return_value={"connected":True,"fps":25}):
            with patch.object(m.subprocess,"run") as run:
                run.return_value.stdout=b"\xff\xd8TEST"
                self.assertEqual(m.snapshot(),b"\xff\xd8TEST")
                self.assertIn(m.BASE+"/video.h264", run.call_args.args[0])
    def test_hevc_snapshot_jpeg(self):
        with patch.object(m, "bridge_status", return_value={"connected": True, "codec": "hevc", "fps": 25}):
            with patch.object(m.subprocess, "run") as run:
                run.return_value.stdout=b"\xff\xd8TEST"
                self.assertEqual(m.snapshot(),b"\xff\xd8TEST")
                self.assertIn(m.BASE+"/video.hevc",run.call_args.args[0])
    def test_unconfigured_detection(self):
        with patch.dict(m.os.environ,{},clear=True):
            self.assertIn("error",m.detect_person())

if __name__=="__main__":
    unittest.main()
