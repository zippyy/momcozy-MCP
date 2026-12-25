import json
import unittest
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

from llm_catalog import (GOAT_MODELS, CatalogError, catalog_models, fetch_catalog,
                         profile_id, subscription_profiles, replace_subscription)
from llm_inference import make_request, parse_settings, parse_profile


class TestSubscriptionCatalog(unittest.TestCase):
    def test_goat_intersects_live_catalog(self):
        raw = {"data": [
            {"id": "gpt-6-luna", "supported_endpoints": ["/v1/chat/completions", "/v1/responses"]},
            {"id": "claude-sonnet-5-6", "supported_endpoints": ["/v1/messages"]},
            {"id": "deepseek/deepseek-v4.1-flash", "supported_endpoints": ["/v1/chat/completions"]},
            {"id": "deepseek/deepseek-v4-pro", "supported_endpoints": ["/v1/chat/completions"]},
            {"id": "premium-model-not-in-goat", "supported_endpoints": ["/v1/chat/completions"]},
            {"id": "typesafe/jev", "supported_endpoints": ["/v1/systemone"]},
            {"id": "Qwen/Qwen3.8-Max", "supported_endpoints": ["/v1/embeddings"]},
        ]}
        models = catalog_models("commandcode-goat", raw)
        self.assertEqual(set(models), {"gpt-6-luna", "claude-sonnet-5-6",
                                      "deepseek/deepseek-v4.1-flash", "deepseek/deepseek-v4-pro"})
        self.assertEqual(models["gpt-6-luna"]["protocol"], "responses")
        self.assertEqual(models["claude-sonnet-5-6"]["protocol"], "messages")
        self.assertTrue(models["deepseek/deepseek-v4.1-flash"]["supports_vision"])
        self.assertFalse(models["deepseek/deepseek-v4-pro"]["supports_vision"])
        self.assertEqual(len(GOAT_MODELS), 86)

    def test_live_image_capability_overrides_roster(self):
        raw = {"data": [
            {"id": "deepseek/deepseek-v4.1-flash", "supported_endpoints": ["/v1/chat/completions"],
             "modalities": {"input": ["text"]}},
            {"id": "deepseek/deepseek-v4-pro", "supported_endpoints": ["/v1/chat/completions"],
             "modalities": {"input": ["text", "image/jpeg"]}},
        ]}
        models = catalog_models("commandcode-goat", raw)
        self.assertFalse(models["deepseek/deepseek-v4.1-flash"]["supports_vision"])
        self.assertTrue(models["deepseek/deepseek-v4-pro"]["supports_vision"])

    def test_go_chat_models_only_and_native_protocol(self):
        raw = {"data": [
            {"id": "claude-model", "type": "chat",
             "api": {"messages": {"base_url": "https://ignored.invalid/"}},
             "modalities": {"input": ["text", "image/jpeg", "image/png"]}},
            {"id": "gpt-model", "type": "chat", "api": {"responses": {}},
             "modalities": {"input": ["text", "image/png"]}},
            {"id": "other-chat", "type": "chat", "api": {"generate-content": {}}},
            {"id": "embedding", "type": "embedding"},
            {"id": "bare-model", "object": "model"},
            {"id": "bad model", "type": "chat"},
        ]}
        models = catalog_models("opencode-go", raw)
        self.assertEqual(set(models), {"claude-model", "gpt-model", "other-chat"})
        self.assertTrue(models["claude-model"]["supports_vision"])
        self.assertFalse(models["gpt-model"]["supports_vision"])
        self.assertEqual(models["other-chat"]["protocol"], "chat")
        profiles = subscription_profiles("opencode-go", models, True)
        settings = parse_settings({"enabled": True, "cameras": ["nursery"], "allow_images": True,
                                   "profiles": profiles}, ["nursery"], lambda _: "test-key")
        for p in settings[2].values():
            request = make_request(p, {})
            self.assertTrue(request.full_url.startswith("https://opencode.ai/inference/go/"))
            self.assertEqual(request.get_header("User-agent"), "Momcozy-MCP/1.0")
            self.assertTrue(request.get_header("X-opencode-session"))
            self.assertNotIn("ignored.invalid", request.full_url)

    def test_full_catalog_profile_limits_and_key_sharing(self):
        raw = {"data": [{"id": model, "supported_endpoints": ["/v1/chat/completions"]}
                        for model in GOAT_MODELS]}
        models = catalog_models("commandcode-goat", raw)
        profiles = subscription_profiles("commandcode-goat", models, True)
        self.assertEqual(len(profiles), 86)
        self.assertEqual(set(p["api_key_file"] for p in profiles.values()), {"llm-commandcode-goat-key"})
        self.assertTrue(all(len(i) <= 40 for i in profiles))
        self.assertEqual(profiles, subscription_profiles("commandcode-goat", models, True))
        self.assertNotEqual(profile_id("opencode-go", "a/b"), profile_id("opencode-go", "a-b"))
        settings = parse_settings({"enabled": True, "cameras": ["nursery"], "allow_images": True,
                                   "profiles": profiles}, ["nursery"], lambda _: "test-key")
        req = make_request(next(iter(settings[2].values())), {})
        self.assertTrue(req.full_url.startswith("https://api.commandcode.ai/provider/v1/"))
        self.assertTrue(req.get_header("Commandcode-session-id"))
        with self.assertRaises(ValueError):
            parse_profile("manual", {"provider": "commandcode-goat", "model": "not-goat",
                                     "api_key_file": "llm-manual-key"}, lambda _: "test-key")

    def test_replace_only_provider_family_and_disable_schedule(self):
        profiles = subscription_profiles("opencode-go", {"one": {"protocol": "chat", "supports_vision": True}}, True)
        config = {"profiles": {"legacy": {"provider": "opencode"}, "other": {"provider": "gemini"},
                               "go-old": {"provider": "opencode-go"}, **profiles},
                  "automatic": {"nursery": {"profile": next(iter(profiles)), "mode": "vision"},
                                "living": {"profile": "legacy", "mode": "metadata"},
                                "office": {"profile": "other", "mode": "metadata"}}}
        self.assertEqual(replace_subscription(config, "opencode-go", profiles), ["nursery", "living"])
        self.assertEqual(set(config["profiles"]), {"other", *profiles})
        self.assertEqual(set(config["automatic"]), {"office"})

    @patch("llm_catalog.urllib.request.build_opener")
    def test_catalog_urls_and_no_key_leak(self, build):
        opener = build.return_value
        reply = MagicMock()
        reply.read.return_value = json.dumps({"data": []}).encode()
        opener.open.return_value.__enter__.return_value = reply
        for provider in ("commandcode-goat", "opencode-go"):
            self.assertEqual(fetch_catalog(provider, "test-key"), {"data": []})
            req = opener.open.call_args.args[0]
            self.assertEqual(req.get_method(), "GET")
            self.assertEqual(req.full_url, {
                "commandcode-goat": "https://api.commandcode.ai/provider/v1/models",
                "opencode-go": "https://opencode.ai/inference/go/v1/models",
            }[provider])
            self.assertEqual(req.get_header("Authorization"), "Bearer test-key" if provider == "opencode-go" else None)
        opener.open.side_effect = HTTPError("https://example.invalid", 403, "secret-body", {}, None)
        with self.assertRaisesRegex(CatalogError, r"HTTP 403"):
            fetch_catalog("opencode-go", "test-key")

    def test_invalid_or_empty_catalog_fails_closed(self):
        for provider in ("commandcode-goat", "opencode-go"):
            for raw in ({}, {"data": []}, {"data": [{"id": "not-chat", "type": "decision"}]}):
                with self.assertRaises(CatalogError):
                    catalog_models(provider, raw)


if __name__ == "__main__":
    unittest.main()
