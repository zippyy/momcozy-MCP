import datetime as dt
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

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
        for changes in ({"ip": "8.8.8.8"}, {"credentials": "../test.json"}, {"detection_interval": 1}):
            self.write("cameras.json", {"cameras": [self.camera | changes]})
            with self.assertRaises(ValueError):
                d.read_config(self.root)
        self.write("cameras.json", {"cameras": [self.camera, self.camera]})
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


class FreshnessTests(unittest.TestCase):
    def test_freshness(self):
        base = {"connected": True, "keyframes": 1, "last_video": d.now()}
        self.assertTrue(d.fresh(base))
        self.assertFalse(d.fresh(base | {"keyframes": 0}))
        self.assertFalse(d.fresh(base | {"connected": False}))
        self.assertFalse(d.fresh(base | {"last_video": "2000-01-01T00:00:00Z"}))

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
                             {"list_cameras", "get_camera_status", "get_snapshot", "detect_person", "get_recent_detections"})
            called = rpc(client, "tools/call", {"name": "list_cameras", "arguments": {}})
            self.assertEqual(called.status_code, 200, called.text)
            self.assertIn("test", called.text)
            snap = rpc(client, "tools/call", {"name": "get_snapshot", "arguments": {"camera_id": "test"}})
            self.assertEqual(snap.status_code, 200)
            self.assertEqual(snap.json()["result"]["content"][0]["type"], "image")
            badhost = client.post("http://evil.example/mcp", headers=auth, json={})
            self.assertGreaterEqual(badhost.status_code, 400)


if __name__ == "__main__":
    unittest.main()
