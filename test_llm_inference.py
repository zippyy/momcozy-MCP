import base64
import io
import json
import unittest
from dataclasses import replace
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from PIL import Image
from llm_inference import (LLMService, LLMError, PRESETS, parse_settings, parse_profile,
                           make_request, parse_response, prepare_image, send_request)

RESULT = {"person_observation": "visible", "summary": "A person-like shape is visible."}
def response(protocol):
    content = json.dumps(RESULT)
    return {
        "chat": {"choices": [{"message": {"content": content}}]},
        "responses": {"output": [{"type": "message", "content": [{"type": "output_text", "text": content}]}]},
        "messages": {"content": [{"type": "text", "text": content}]},
        "gemini": {"candidates": [{"content": {"parts": [{"text": content}]}}]},
    }[protocol]


class TestLLM(unittest.TestCase):
    def settings(self, images=False, **kwargs):
        return parse_settings({"enabled": True, "cameras": ["nursery"], "allow_images": images,
            "profiles": {"test": {"provider": "gemini", "model": "model", "vision": True,
                                  "api_key_file": "llm-test-key"}}, **kwargs},
            ["nursery"], lambda _: "secret-test-key")

    def test_adapters(self):
        for provider, (default, _, protocols) in PRESETS.items():
            if provider == "custom":
                continue
            for protocol in protocols:
                with self.subTest(provider=provider, protocol=protocol):
                    p = parse_profile("test", {"provider": provider, "model": {"deepseek": "deepseek-flash", "commandcode-goat": "deepseek/deepseek-v4.1-flash"}.get(provider, "model"),
                                      "protocol": protocol, "api_key_file": "llm-test-key", "vision": True}, lambda _: "secret-key")
                    request = make_request(p, {"test": 1}, b"jpeg")
                    body = json.loads(request.data)
                    self.assertNotIn("secret-key", request.full_url)
                    self.assertNotIn("secret-key", request.data.decode())
                    self.assertEqual(request.get_method(), "POST")
                    if provider in ("commandcode", "commandcode-goat"):
                        self.assertTrue(request.get_header("Commandcode-session-id"))
                    if provider.startswith("opencode"):
                        self.assertTrue(request.get_header("X-opencode-session"))
                    self.assertIn(base64.b64encode(b"jpeg").decode(), request.data.decode())
                    self.assertEqual(parse_response(p, response(protocol), "vision"), RESULT)
                    self.assertEqual(parse_response(p, response(protocol), "metadata")["person_observation"], "not_assessed")
                    if provider in ("openai", "codex") and protocol == "responses":
                        self.assertIs(body["store"], False)

    def test_deepseek_flash_vision(self):
        raw = {"provider": "deepseek", "model": "deepseek-flash", "vision": True,
               "api_key_file": "llm-test-key", "image_scope": "full"}
        for model in ("deepseek-flash", "deepseek-v4-flash", "deepseek-v4-flash-vision-exp"):
            profile = parse_profile("test", dict(raw, model=model), lambda _: "test-key")
            self.assertTrue(profile.public(True)["vision"])
            self.assertFalse(profile.public(False)["vision"])
        with self.assertRaises(ValueError):
            parse_profile("test", dict(raw, model="deepseek-v4-pro"), lambda _: "test-key")
        settings = parse_settings({"enabled": True, "cameras": ["nursery"], "allow_images": True,
                                   "profiles": {"test": raw}}, ["nursery"], lambda _: "test-key")
        jpg = io.BytesIO()
        Image.new("RGB", (1280, 720), "red").save(jpg, format="JPEG")
        camera = Mock()
        camera.recent.return_value = []
        camera.snapshot.return_value = jpg.getvalue()
        transport = Mock(return_value=response("chat"))
        service = LLMService(settings, {"nursery": camera}, transport=transport)
        self.assertTrue(service.info("nursery")["profiles"][0]["vision"])
        with self.assertRaises(LLMError):
            service.analyze("nursery", "test", "vision", False)
        camera.snapshot.assert_not_called()
        transport.assert_not_called()
        result = service.analyze("nursery", "test", "vision", True)
        self.assertEqual(result["person_observation"], "visible")
        req = transport.call_args[0][0]
        self.assertEqual(req.full_url, "https://api.deepseek.com/chat/completions")
        body = json.loads(req.data)
        self.assertEqual(body["model"], "deepseek-flash")
        self.assertEqual(body["thinking"], {"type": "disabled"})
        self.assertEqual(body["messages"][1]["content"][0]["type"], "text")
        image_url = body["messages"][1]["content"][1]["image_url"]["url"]
        self.assertTrue(image_url.startswith("data:image/jpeg;base64,"))
        with Image.open(io.BytesIO(base64.b64decode(image_url.split(",", 1)[1]))) as im:
            self.assertEqual(im.size, (960, 540))
        body = json.loads(make_request(settings[2]["test"], {}).data)
        self.assertIsInstance(body["messages"][1]["content"], str)
        self.assertNotIn("thinking", body)

    def test_metadata_only(self):
        camera = Mock()
        camera.recent.return_value = [{"person_count": 1, "device_id": "private", "timestamp": "private"}]
        activity = Mock()
        activity.current.return_value = [{"kind": "cry", "active": False, "score": .1, "metrics": {"secret": "private"}}]
        transport = Mock(return_value=response("gemini"))
        service = LLMService(self.settings(), {"nursery": camera}, activity, transport=transport)
        with self.assertRaises(LLMError):
            service.analyze("nursery", "test", "vision", True)
        camera.snapshot.assert_not_called()
        result = service.analyze("nursery", "test")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["person_observation"], "not_assessed")
        payload = transport.call_args[0][0].data.decode()
        self.assertNotIn("private", payload.replace("private camera monitoring system", ""))
        self.assertNotIn("nursery", payload)
        self.assertNotIn("inline_data", payload)
        self.assertNotIn("secret-test-key", str(service.info("nursery")))
        with self.assertRaises(LLMError):
            service.analyze("nursery", "test")
        self.assertFalse(service.info("other")["enabled"])
        camera.snapshot.assert_not_called()

    def test_opt_in_and_crop(self):
        camera = Mock()
        camera.recent.return_value = []
        output = io.BytesIO()
        Image.new("RGB", (1280, 720), "red").save(output, format="JPEG", comment=b"private metadata")
        camera.snapshot.return_value = output.getvalue()
        regions = Mock()
        regions.get.return_value = [.25, .25, .75, .75]
        transport = Mock(return_value=response("gemini"))
        service = LLMService(self.settings(True), {"nursery": camera}, regions=regions, transport=transport)
        with self.assertRaises(LLMError):
            service.analyze("nursery", "test", "vision", False)
        camera.snapshot.assert_not_called()
        result = service.analyze("nursery", "test", "vision", True)
        self.assertEqual(result["person_observation"], "visible")
        image = json.loads(transport.call_args[0][0].data)["contents"][0]["parts"][1]["inline_data"]["data"]
        with Image.open(io.BytesIO(base64.b64decode(image))) as im:
            self.assertEqual(im.size, (640, 360))
            self.assertFalse(im.info.get("comment"))
        with self.assertRaises(LLMError):
            prepare_image(camera, None, "region")

    def test_local_custom_and_invalid_urls(self):
        raw = {"provider": "custom", "model": "local", "no_key": True,
               "allow_insecure_local": True, "base_url": "http://192.168.1.2:11434/v1"}
        profile = parse_profile("local", raw, lambda _: "")
        self.assertEqual(make_request(profile, {}).full_url, raw["base_url"] + "/chat/completions")
        for url in ("http://example.com/v1", "https://user:pass@localhost/v1", "https://localhost/v1?key=secret"):
            with self.assertRaises(ValueError):
                parse_profile("local", dict(raw, base_url=url), lambda _: "")
        with self.assertRaises(ValueError):
            parse_profile("local", dict(raw, allow_insecure_local=False), lambda _: "")

    def test_schedule_validation(self):
        auto = {"nursery": {"profile": "test", "mode": "vision", "interval_seconds": 120}}
        with self.assertRaises(ValueError):
            self.settings(False, automatic=auto)
        self.assertEqual(self.settings(True, automatic=auto)[4], auto)
        with self.assertRaises(ValueError):
            self.settings(True, automatic={"nursery": dict(auto["nursery"], interval_seconds=1)})

    def test_authenticated_dashboard_and_mcp(self):
        import docker_service as d
        from starlette.testclient import TestClient
        camera = Mock()
        camera.recent.return_value = []
        service = LLMService(self.settings(True), {"nursery": camera},
                             transport=Mock(return_value=response("gemini")))
        token = b"t" * 43
        auth = {"Authorization": "Bearer " + token.decode(),
                "Accept": "application/json, text/event-stream",
                "MCP-Protocol-Version": "2025-03-26"}
        app = d.make_app({"nursery": camera}, d.Detector("/nonexistent"), token, 8080, [], llm=service)
        with TestClient(app, base_url="http://127.0.0.1:8080") as client:
            url = "/api/cameras/nursery/llm"
            self.assertEqual(client.get(url).status_code, 401)
            self.assertEqual(client.post(url, json={"profile": "test"}).status_code, 401)
            self.assertEqual(client.post(url, headers=dict(auth, Origin="https://evil.example"), json={}).status_code, 421)
            self.assertEqual(client.post(url, headers=auth, content=b"x"*1025).status_code, 413)
            self.assertEqual(client.post(url, headers=auth, json={"profile": "test", "mode": "vision"}).status_code, 400)
            service.transport.assert_not_called()
            self.assertEqual(client.get(url, headers=auth).json()["profiles"][0]["id"], "test")
            self.assertNotIn("secret-test-key", client.get(url, headers=auth).text)
            result = client.post(url, headers=auth, json={"profile": "test"}).json()
            self.assertEqual(result["status"], "ok")
            self.assertEqual(client.get(url, headers=auth).json()["latest"], result)
            def rpc(method, params=None):
                return client.post("/mcp", headers=auth, json={"jsonrpc": "2.0", "id": 1,
                                   "method": method, "params": params or {}}).json()
            self.assertIn("result", rpc("initialize", {"protocolVersion": "2025-03-26",
                "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}))
            tools = {t["name"] for t in rpc("tools/list")["result"]["tools"]}
            self.assertTrue({"list_llm_profiles", "analyze_camera", "get_latest_llm_analysis"} <= tools)
            self.assertIn("test", str(rpc("tools/call", {"name": "get_latest_llm_analysis",
                                                       "arguments": {"camera_id": "nursery"}})))
            self.assertEqual(service.transport.call_count, 1)

    def test_invalid_response_and_no_leak(self):
        p = self.settings()[2]["test"]
        with self.assertRaises(LLMError):
            parse_response(p, {"error": "secret provider error"}, "metadata")
        with patch("urllib.request.build_opener") as opener:
            opener.return_value.open.side_effect = HTTPError("https://example.com", 401, "secret", {}, io.BytesIO(b"private"))
            with self.assertRaisesRegex(LLMError, "HTTP 401") as error:
                send_request(make_request(p, {}))
            self.assertNotIn("secret", str(error.exception))
        camera = Mock()
        camera.recent.return_value = []
        service = LLMService(self.settings(), {"nursery": camera},
                             transport=Mock(side_effect=Exception("private-key")))
        self.assertNotIn("private-key", str(service.analyze("nursery", "test")))
        self.assertEqual(service.info("nursery")["latest"]["status"], "error")


if __name__ == "__main__":
    unittest.main()
