"""Subscription catalog import. No camera data or inference calls are involved."""
import hashlib
import json
import re
import urllib.error
import urllib.request

# GOAT roster from https://commandcode.ai/docs/plans/goat (2026-12-25), matched to API model IDs.
# Decision-only models excluded. Boolean: all three capabilities (text, vision, reasoning) shown in the registry;
# the live API's explicit modalities override this conservative fallback.
GOAT_MODELS = {
    "tencent/hy4.1-flash": True,
    "claude-sonnet-5-6": True,
    "subquadratic/subq-savant-1.5": True,
    "google/gemini-helium": True,
    "mistral/mistral-5-flash": True,
    "mistral/mistral-5-nano": True,
    "deepseek/deepseek-v4.1-flash": True,
    "deepseek/deepseek-v4.1-flash-fast": True,
    "meta/muse-ember-1.1": True,
    "stealth/crux-alpha:free": True,
    "thinkingmachines/inkling-2-small": True,
    "minimax/minimax-m4": True,
    "recursive/flint-v1.1:free": False,
    "zai-org/GLM-5.4": True,
    "subquadratic/subq-savant-1.4": True,
    "reflection/beam-contributor:free": False,
    "amazon/ergo-1.0": False,
    "stepfun/Step-5": True,
    "thinkingmachines/inkling-2-mini": True,
    "Qwen/Qwen4-Max": True,
    "tencent/hy4-flash": True,
    "meta/muse-ember": True,
    "deepseek/deepseek-v4.1-flash-ultrafast": True,
    "tencent/hy4": True,
    "inclusionai/ling-3.1-flash-1019": False,
    "mistral/mistral-large-4": True,
    "moonshotai/Kimi-K3.1-Pro": True,
    "ornith/ornith-1.5-122b": True,
    "minimax/minimax-m3.1-flash": True,
    "meta/muse-spark-open": True,
    "nvidia/nemotron-3.5-super-vl": True,
    "inclusionai/ling-3.1-flash": False,
    "claude-haiku-5-5": True,
    "stealth/glyph-cluster:free": False,
    "claude-sonnet-5-5": True,
    "gpt-6-luna": True,
    "Qwen/Qwen3.8-Max-Prime": True,
    "xiaomi/mimo-v2.6-flash": True,
    "xiaomi/mimo-v2.6-pro": True,
    "xiaomi/mimo-v2.6-pro-ultraspeed": True,
    "xai/grok-4.7": True,
    "z-ai/glm-5.3-flashx": True,
    "Qwen/Qwen3.8-Omni-Flash": True,
    "google/gemini-3.8-flash": True,
    "meta/muse-spark-1.3": True,
    "Qwen/Qwen3.8-Max-0902": True,
    "tencent/hy4-preview": False,
    "z-ai/glm-5.3-flash": True,
    "meituan/LongCat-2.0": False,
    "Qwen/Qwen3.8-Flash": True,
    "deepseek/deepseek-v4-flash-fast": False,
    "deepseek/deepseek-v4-flash-vision-exp": True,
    "zai-org/GLM-5.3": False,
    "Qwen/Qwen3.8-27B": True,
    "deepseek/deepseek-v4-pro": False,
    "google/gemini-3.7-flash": True,
    "xai/grok-4.6": True,
    "meta/muse-spark-1.2": True,
    "Qwen/Qwen3.8-Max": True,
    "deepseek/deepseek-v4-flash": False,
    "thinkingmachines/inkling-small": True,
    "Qwen/Qwen3.7-Flash": True,
    "thinkingmachines/inkling": True,
    "moonshotai/Kimi-K3": True,
    "gpt-5.6-luna": True,
    "gpt-5.6-sol": True,
    "xai/grok-4.5": True,
    "tencent/hy3-paid": False,
    "zai-org/GLM-5.2-Fast": False,
    "zai-org/GLM-5.2": False,
    "moonshotai/Kimi-K2.7-Code-Highspeed": True,
    "moonshotai/Kimi-K2.7-Code": True,
    "nvidia/nemotron-3-ultra-550b-a55b": False,
    "MiniMaxAI/MiniMax-M3": True,
    "Qwen/Qwen3.7-Plus": True,
    "stepfun/Step-3.7-Flash": True,
    "Qwen/Qwen3.7-Max": False,
    "stepfun/Step-3.5-Flash": False,
    "zai-org/GLM-5.1": False,
    "MiniMaxAI/MiniMax-M2.7": False,
    "Qwen/Qwen3.6-Max-Preview": False,
    "Qwen/Qwen3.6-Plus": True,
    "moonshotai/Kimi-K2.6": False,
    "zai-org/GLM-5": False,
    "moonshotai/Kimi-K2.5": False,
    "MiniMaxAI/MiniMax-M2.5": False,
}

PLAN_URLS = {
    "commandcode-goat": "https://api.commandcode.ai/provider/v1/models",
    "opencode-go": "https://opencode.ai/inference/go/v1/models",
}
PLAN_ALIASES = {"commandcode": "commandcode-goat", "opencode": "opencode-go"}
MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,179}\Z")
ROUTES = {"chat-completions": "chat", "chat/completions": "chat",
          "responses": "responses", "messages": "messages"}


class CatalogError(ValueError):
    """Sanitized errors; no credential or provider response text."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fetch_catalog(provider, key):
    """Discover only on the fixed catalog URL; GOAT uses the public list."""
    headers = {"Accept": "application/json", "User-Agent": "Momcozy-MCP/1.0"}
    if provider == "opencode-go":
        if not isinstance(key, str) or not re.fullmatch(r"[!-~]{1,8192}", key):
            raise CatalogError("Invalid API key")
        headers["Authorization"] = "Bearer " + key
    try:
        req = urllib.request.Request(PLAN_URLS[provider], headers=headers)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        with opener.open(req, timeout=20) as reply:
            raw = reply.read(4 * 1024 * 1024 + 1)
        if len(raw) > 4 * 1024 * 1024:
            raise CatalogError("Catalog exceeds size limit")
        return json.loads(raw)
    except urllib.error.HTTPError as exc:
        raise CatalogError(f"Catalog request failed (HTTP {exc.code})") from None
    except (OSError, ValueError, TypeError, KeyError):
        raise CatalogError("Catalog request failed or returned invalid JSON") from None


def jpeg_support(row, fallback=False):
    modalities = row.get("modalities")
    inputs = modalities.get("input") if isinstance(modalities, dict) else None
    if not isinstance(inputs, list):
        # Also accept OpenAI-compatible providers' explicit image input metadata.
        architecture = row.get("architecture")
        inputs = architecture.get("input_modalities") if isinstance(architecture, dict) else None
    if isinstance(inputs, list):
        return any(x in ("image", "image/jpeg", "image/*") for x in inputs)
    caps = row.get("capabilities")
    if isinstance(caps, dict):
        vision = caps.get("vision")
        if isinstance(vision, dict):
            vision = vision.get("supported")
        if type(vision) is bool:
            return vision
    if type(row.get("supports_vision")) is bool:
        return row["supports_vision"]
    return fallback


def command_protocol(row):
    endpoints = row.get("supported_endpoints")
    if not isinstance(endpoints, list):
        return None
    allowed = set()
    for route in endpoints:
        if not isinstance(route, str):
            continue
        route = route.removeprefix("/provider/v1/").removeprefix("/v1/").lstrip("/")
        if route in ROUTES:
            allowed.add(ROUTES[route])
    model = row["id"].lower()
    if model.startswith("claude") and "messages" in allowed:
        return "messages"
    if model.startswith("gpt") and "responses" in allowed:
        return "responses"
    return next((p for p in ("chat", "messages", "responses") if p in allowed), None)


def go_protocol(row):
    api = row.get("api")
    if isinstance(api, dict):
        for route in ("messages", "responses", "chat-completions"):
            if route in api:
                return ROUTES[route]
    # Console documents Chat Completions translation for every text model.
    return "chat"


def catalog_models(provider, raw):
    """Return exact model identifiers, compatible protocols and JPEG capability."""
    if provider not in PLAN_URLS:
        raise CatalogError("Unsupported subscription")
    rows = raw.get("data") if isinstance(raw, dict) else None
    if not isinstance(rows, list) or len(rows) > 1000:
        raise CatalogError("Unexpected catalog response")
    goat = {k.lower(): v for k, v in GOAT_MODELS.items()}
    models = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        model = row.get("id")
        if not isinstance(model, str) or not MODEL_ID.fullmatch(model):
            continue
        if provider == "commandcode-goat":
            if model.lower() not in goat or row.get("type") not in (None, "chat"):
                continue
            protocol = command_protocol(row)
            vision = jpeg_support(row, goat[model.lower()])
        else:
            # A bare OpenAI model entry cannot establish the model type.
            if row.get("type") != "chat":
                continue
            protocol = go_protocol(row)
            vision = jpeg_support(row)
        if protocol:
            models[model] = {"protocol": protocol, "supports_vision": vision}
    if not models:
        raise CatalogError("No compatible subscription chat models in the catalog")
    return dict(sorted(models.items(), key=lambda item: item[0].lower()))


def profile_id(provider, model):
    # Stable across refresh; distinguish punctuation/case variants and keep <=40 chars.
    slug = re.sub(r"[^a-z0-9]+", "-", model.lower()).strip("-")
    digest = hashlib.sha256(model.encode()).hexdigest()[:10]
    width = 40 - len(provider) - len(digest) - 2
    return f"{provider}-{slug[:width]}-{digest}"


def subscription_profiles(provider, models, vision=False, image_scope="region"):
    key_file = f"llm-{provider}-key"
    return {
        profile_id(provider, model): {
            "provider": provider, "model": model, "protocol": info["protocol"],
            "api_key_file": key_file,
            "vision": vision and info["supports_vision"], "image_scope": image_scope,
        }
        for model, info in models.items()
    }


def replace_subscription(raw, provider, profiles):
    """Replace the selected provider family only; never silently switch a schedule."""
    family = {provider, *(alias for alias, plan in PLAN_ALIASES.items() if plan == provider)}
    existing = raw.setdefault("profiles", {})
    removed = {name for name, info in existing.items() if info.get("provider") in family}
    kept = {name: info for name, info in existing.items() if name not in removed}
    if kept.keys() & profiles.keys():
        raise CatalogError("Imported profile conflicts with an existing profile")
    raw["profiles"] = {**kept, **profiles}
    automatic = raw.setdefault("automatic", {})
    disabled = []
    for camera, entry in list(automatic.items()):
        if entry.get("profile") in removed:
            # Refresh may change the key, protocol or image scope. Never carry
            # forward consent for recurring requests to the refreshed family.
            del automatic[camera]
            disabled.append(camera)
    return disabled
