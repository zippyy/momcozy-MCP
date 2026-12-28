import datetime as dt
import json
import io
import sys
import socket
import types
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, Mock, patch

from starlette.testclient import TestClient
import docker_service as d


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.camera = {"id": "test", "ip": "192.168.1.20", "credentials": "test.json", "detection_interval": 15}
        self.write("test.json", {"device_id": "test", "local_key": "0"*16, "p2p_password": "test", "uid": "test"})
        self.write("cameras.json", {"cameras": [self.camera]})

    def write(self, name, content):
        path = self.root / name
        path.write_text(json.dumps(content))
        path.chmod(0o600)
        return path

    def test_valid(self):
        c, = d.read_config(self.root)
        self.assertEqual((c.port, c.id, c.interval), (8765, "test", 15))
        self.assertIn("--credentials", d.CameraRuntime(c).command())

    def test_reject_public_duplicate_and_paths(self):
        for changes in ({"ip": "8.8.8.8"}, {"credentials": "../test.json"}, {"detection_interval": -1}):
            self.write("cameras.json", {"cameras": [self.camera | changes]})
            with self.assertRaises(ValueError):
                d.read_config(self.root)
        self.write("cameras.json", {"cameras": [self.camera, self.camera]})
        with self.assertRaises(ValueError):
            d.read_config(self.root)

    def test_custom_bridge_port(self):
        self.write("cameras.json", {"cameras":[self.camera | {"bridge_port":18765}]})
        c,=d.read_config(self.root)
        self.assertEqual(c.port,18765)
        self.assertEqual(d.CameraRuntime(c).base,"http://127.0.0.1:18765")
        for invalid in (0, 65536, "18765", True):
            self.write("cameras.json", {"cameras":[self.camera | {"bridge_port":invalid}]})
            with self.assertRaises(ValueError):
                d.read_config(self.root)
        self.write("second.json", {"device_id":"second","local_key":"0"*16,"p2p_password":"test","uid":"test"})
        self.write("cameras.json", {"cameras":[self.camera | {"bridge_port":18765},
                      self.camera | {"id":"other","ip":"192.168.1.21","credentials":"second.json","bridge_port":18765}]})
        with self.assertRaises(ValueError):
            d.read_config(self.root)

    def test_reject_insecure_mode(self):
        (self.root / "test.json").chmod(0o644)
        with self.assertRaises(ValueError):
            d.read_config(self.root)

    def test_token(self):
        path = self.root / "api-token"
        path.write_bytes(b"a" * 43 + b"\n")
        path.chmod(0o600)
        self.assertEqual(d.read_token(self.root), b"a" * 43)
        path.chmod(0o644)
        with self.assertRaises(ValueError):
            d.read_token(self.root)


class PortTests(unittest.TestCase):
    def test_recently_closed_connection_does_not_block_restart(self):
        with socket.socket() as listener:
            listener.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
            listener.bind(("127.0.0.1",0))
            port=listener.getsockname()[1]
            listener.listen()
            with socket.create_connection(("127.0.0.1",port),timeout=2) as client:
                server,_=listener.accept()
                with server:
                    server.shutdown(socket.SHUT_WR)
                    self.assertEqual(client.recv(1),b"")
                    client.shutdown(socket.SHUT_WR)
                    self.assertEqual(server.recv(1),b"")
        d.check_bridge_port(port)

    def test_active_listener_is_rejected_even_with_reuse(self):
        with socket.socket() as listener:
            listener.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
            listener.bind(("127.0.0.1",0))
            listener.listen()
            with self.assertRaises(OSError):
                d.check_bridge_port(listener.getsockname()[1])


class FreshnessTests(unittest.TestCase):
    def test_freshness(self):
        base = {"connected": True, "keyframes": 1, "last_video": d.now()}
        self.assertTrue(d.fresh(base))
        self.assertFalse(d.fresh(base | {"keyframes": 0}))
        self.assertFalse(d.fresh(base | {"connected": False}))
        self.assertFalse(d.fresh(base | {"last_video": "2000-01-01T00:00:00Z"}))

    def test_audio_freshness(self):
        base = {"connected":True,"audio_units":10,"audio_sample_rate":16000,"audio_channels":1,
                "last_audio":d.now()}
        self.assertTrue(d.fresh_audio(base))
        self.assertFalse(d.fresh_audio(base | {"last_audio":"2000-01-01T00:00:00Z"}))
        self.assertFalse(d.fresh_audio(base | {"audio_units":0}))


    def test_detection_unavailable_is_not_zero(self):
        c = d.Camera("test", "192.168.1.20", Path("/nonexistent"), "hevc", 0, 8765)
        runtime = d.CameraRuntime(c)
        result = runtime.detect(d.Detector("/nonexistent"))
        self.assertIn("error", result)
        self.assertNotIn("person_count", result)
        self.assertEqual(runtime.recent(), [result])

    def test_snapshot_requires_freshness(self):
        c = d.Camera("test", "192.168.1.20", Path("/nonexistent"), "hevc", 0, 8765)
        with self.assertRaises(RuntimeError):
            d.CameraRuntime(c).snapshot()


class BridgeWatchdogTests(unittest.TestCase):
    def test_startup_wait_then_recover(self):
        w = d.BridgeWatchdog(0)
        self.assertIsNone(w.observe({"ready": False}, 89))
        self.assertEqual(w.observe({"ready": False}, 90), "no fresh stream after startup")

    def test_transient_outage_resets_timer(self):
        w = d.BridgeWatchdog(0)
        self.assertIsNone(w.observe({"ready": True, "keyframes": 3}, 10))
        self.assertIsNone(w.observe({"ready": False}, 69))
        self.assertIsNone(w.observe({"ready": True, "keyframes": 1}, 70))
        self.assertIsNone(w.observe({"ready": False}, 129))
        self.assertEqual(w.observe({"ready": False}, 130), "stream unavailable")

    def test_ready_raw_packets_but_no_new_keyframes(self):
        w = d.BridgeWatchdog(0)
        self.assertIsNone(w.observe({"ready": True, "keyframes": 5}, 10))
        self.assertIsNone(w.observe({"ready": True, "keyframes": 5}, 99))
        self.assertEqual(w.observe({"ready": True, "keyframes": 5}, 100), "no new keyframes")

    def test_healthy_progress_never_restarts(self):
        w = d.BridgeWatchdog(0)
        for at in range(5, 600, 5):
            self.assertIsNone(w.observe({"ready": True, "keyframes": at}, at))

    def test_cli_reconnect_uses_private_tokens_and_specific_camera(self):
        admin_file = Mock()
        admin_file.read_text.return_value = "b"*64
        opener = MagicMock()
        response = opener.open.return_value.__enter__.return_value
        response.status = 202
        response.read.return_value = b'{"camera_id":"nursery","reconnect_requested":true}'
        with patch.object(sys, "argv", ["docker_service.py", "--reconnect-camera", "nursery"]), \
             patch("docker_service.read_token", return_value=b"a"*43), \
             patch("docker_service.private_file", return_value=admin_file), \
             patch("docker_service.urllib.request.build_opener", return_value=opener), \
             patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(d.main(), 0)
        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url.split(":")[0], "http")
        self.assertTrue(request.full_url.endswith("/api/platform/cameras/nursery/reconnect"))
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.get_header("Authorization"), "Bearer " + "a"*43)
        self.assertEqual(request.get_header("X-momcozy-vpn-admin"), "b"*64)
        self.assertEqual(out.getvalue().strip(), "Reconnect requested for nursery")

    def test_supervisor_terminates_and_kills_only_stalled_child(self):
        c = d.Camera("nursery", "192.168.1.20", Path("/unused"), "hevc", 0, 8765)
        runtime = d.CameraRuntime(c)
        other = d.CameraRuntime(d.dataclasses.replace(c, id="remote-nursery", port=8766))
        runtime.status = Mock(return_value={"ready": False})
        proc = Mock()
        proc.poll.return_value = None
        proc.wait.side_effect = [d.subprocess.TimeoutExpired("bridge", 5), 0]
        # Simulate elapsed monotonic time without waiting for real seconds.
        clock = [0]
        def advance(seconds):
            clock[0] += seconds
            return clock[0] >= 92
        with patch("docker_service.time.monotonic", side_effect=lambda: clock[0]), \
             patch.object(runtime.stop, "wait", side_effect=advance), \
             patch.object(runtime.stop, "is_set", side_effect=lambda: clock[0] >= 92), \
             patch("docker_service.subprocess.Popen", return_value=proc):
            runtime.supervise()
        proc.terminate.assert_called_once()
        proc.kill.assert_called_once()
        self.assertEqual(runtime.watchdog_restarts, 1)
        self.assertEqual(other.watchdog_restarts, 0)
        self.assertFalse(other.restart.is_set())


class SensitivityTests(unittest.TestCase):
    def test_person_inference_uses_configurable_parameters(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow omitted from transport-only image")
        mock_module=types.ModuleType("ultralytics")
        mock_module.YOLO=Mock()
        mock_module.settings=Mock()
        model=mock_module.YOLO.return_value
        model.names={0:"person",1:"bicycle"}
        model.predict.return_value=[Mock(boxes=None)]
        buf=io.BytesIO()
        Image.new("RGB",(128,72)).save(buf,format="JPEG")
        with patch.dict(sys.modules,{"ultralytics":mock_module}):
            detector=d.Detector("/unused.pt",.15,1280,low_light=False)
            result=detector.infer(buf.getvalue())
            self.assertEqual((result["person_count"],result["detections"]),(0,[]))
            kwargs=model.predict.call_args.kwargs
            self.assertEqual((kwargs["conf"],kwargs["imgsz"],kwargs["classes"]),(.15,1280,[0]))

    def test_cadence_accounts_for_processing_time(self):
        runtime=d.CameraRuntime(d.Camera("test","192.168.1.20",Path("/unused"),"hevc",5,8765))
        runtime.stop=Mock()
        runtime.stop.wait.side_effect=[False,False,True]
        runtime.detect=Mock()
        with patch("docker_service.time.monotonic",side_effect=[100,103,106,114]):
            runtime.continuous(Mock())
        self.assertEqual([c.args[0] for c in runtime.stop.wait.call_args_list],[5,2,1])
        self.assertEqual(runtime.detect.call_count,2)


class HistoryTests(unittest.TestCase):
    def test_persistence_isolation_and_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            h = d.History(path)
            for index in range(501):
                h.append("a", {"person_count": index})
            h.append("b", {"person_count": 5})
            h.db.close()
            h = d.History(path)
            self.addCleanup(h.db.close)
            self.assertEqual(len(h.recent("a", 1000)), 500)
            self.assertEqual(h.recent("a", 1), [{"person_count": 500}])
            self.assertEqual(h.recent("b", 1), [{"person_count": 5}])


class HTTPTests(unittest.TestCase):
    def test_authenticated_mcp(self):
        camera = Mock()
        camera.status.return_value = {"camera_id": "test", "ready": True}
        camera.snapshot.return_value = b"\xff\xd8\xff\xd9"
        token = b"x" * 43
        app = d.make_app({"test": camera}, d.Detector("/nonexistent"), token, 8080, [])
        auth = {"Authorization": "Bearer " + token.decode(),
                "Accept": "application/json, text/event-stream",
                "MCP-Protocol-Version": "2025-03-26"}
        def rpc(client, method, params=None, request_id=1):
            return client.post("/mcp", headers=auth, json={"jsonrpc": "2.0", "id": request_id,
                               "method": method, "params": params or {}})
        with TestClient(app, base_url="http://127.0.0.1:8080") as client:
            self.assertEqual(client.get("/healthz").status_code, 401)
            self.assertEqual(client.get("/healthz", headers=auth).status_code, 200)
            self.assertEqual(client.post("/mcp", json={}).status_code, 401)
            self.assertEqual(client.post("/mcp", headers={"Authorization": "Bearer invalid"}).status_code, 401)
            init = rpc(client, "initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                             "clientInfo": {"name": "test", "version": "1"}})
            self.assertEqual(init.status_code, 200, init.text)
            listed = rpc(client, "tools/list")
            self.assertEqual(listed.status_code, 200, listed.text)
            self.assertEqual({tool["name"] for tool in listed.json()["result"]["tools"]},
                             {"list_cameras", "get_camera_status", "get_snapshot", "detect_person", "get_recent_detections", "get_camera_activity", "get_recent_events", "get_camera_telemetry", "get_temperature_history", "get_camera_recordings"})
            called = rpc(client, "tools/call", {"name": "list_cameras", "arguments": {}})
            self.assertEqual(called.status_code, 200, called.text)
            self.assertIn("test", called.text)
            snap = rpc(client, "tools/call", {"name": "get_snapshot", "arguments": {"camera_id": "test"}})
            self.assertEqual(snap.status_code, 200)
            self.assertEqual(snap.json()["result"]["content"][0]["type"], "image")
            badhost = client.post("http://evil.example/mcp", headers=auth, json={})
            self.assertGreaterEqual(badhost.status_code, 400)


class DashboardTests(unittest.TestCase):
    def test_public_shell_and_authenticated_data(self):
        camera = Mock()
        camera.status.return_value = {"camera_id": "test", "ready": True}
        camera.snapshot.return_value = b"\xff\xd8\xff\xd9"
        camera.recent.return_value = [{"person_count": 1, "detections": [{"confidence": 0.7}]}]
        camera.detect.return_value = {"person_count": 1}
        token = b"x" * 43
        auth = {"Authorization": "Bearer " + token.decode()}
        activity = Mock()
        activity.current.return_value = [{"kind":"motion","active":True}]
        activity.recent.return_value = [{"kind":"cry","active":None}]
        app = d.make_app({"test": camera}, d.Detector("/nonexistent"), token, 8080, [], activity)
        with TestClient(app, base_url="http://127.0.0.1:8080") as client:
            for path in ("/", "/dashboard.js", "/dashboard.css"):
                response = client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers["cache-control"], "no-store")
                self.assertIn("frame-ancestors 'none'", response.headers["content-security-policy"])
                self.assertNotIn(token, response.content)
            self.assertEqual(client.get("/api/cameras").status_code, 401)
            self.assertEqual(client.get("/api/cameras/test/snapshot").status_code, 401)
            self.assertEqual(client.get("/api/cameras/test/detections").status_code, 401)
            self.assertEqual(client.get("/api/cameras/test/activity").status_code, 401)
            self.assertEqual(client.get("/api/cameras/test/events").status_code, 401)
            self.assertEqual(client.get("/api/cameras/test/activity", headers=auth).json(), activity.current.return_value)
            self.assertEqual(client.get("/api/cameras/test/events", headers=auth).json(), activity.recent.return_value)
            self.assertEqual(client.post("/api/cameras/test/detect").status_code, 401)
            camera.snapshot.assert_not_called()
            camera.detect.assert_not_called()
            self.assertEqual(client.get("/api/cameras", headers=auth).json(),
                             [{"camera_id": "test", "ready": True}])
            r = client.get("/api/cameras/test/snapshot", headers=auth)
            self.assertEqual(r.headers["content-type"], "image/jpeg")
            self.assertEqual(r.headers["cache-control"], "no-store")
            self.assertEqual(r.content, camera.snapshot.return_value)
            self.assertEqual(client.get("/api/cameras/test/detections", headers=auth).json(), camera.recent.return_value)
            camera.recent.assert_called_with(50)
            self.assertEqual(client.post("/api/cameras/test/detect", headers=auth | {"Origin":"http://127.0.0.1:8080"}).json(), camera.detect.return_value)
            self.assertEqual(client.get("/api/cameras/test/detect", headers=auth).status_code, 405)
            self.assertEqual(client.get("/api/cameras/unknown/snapshot", headers=auth).status_code, 404)
            self.assertEqual(client.get("/api/cameras", headers=auth | {"Origin":"https://evil.example"}).status_code, 421)
            self.assertEqual(client.get("http://evil.example/api/cameras", headers=auth).status_code, 421)
            self.assertEqual(client.get("http://evil.example/").status_code, 421)
            camera.snapshot.side_effect = RuntimeError("private error details")
            r = client.get("/api/cameras/test/snapshot", headers=auth)
            self.assertEqual(r.status_code, 503)
            self.assertNotIn("private error details", r.text)

    def test_explicit_remote_host(self):
        token = b"x" * 43
        app = d.make_app({}, d.Detector("/nonexistent"), token, 8080, ["monitor.example:443"])
        with TestClient(app, base_url="https://monitor.example:443") as client:
            auth = {"Authorization": "Bearer " + token.decode(), "Host": "monitor.example:443"}
            self.assertEqual(client.get("/", headers={"Host": "monitor.example:443"}).status_code, 200)
            self.assertEqual(client.get("/api/cameras", headers=auth).status_code, 200)


if __name__ == "__main__":
    unittest.main()
