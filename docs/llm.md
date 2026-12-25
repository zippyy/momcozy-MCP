# Bring your own key (BYOK) inference

The optional LLM service runs alongside the local YOLO, motion and cry-like audio detectors. It is **disabled unless explicitly configured**. Inference is supplemental, not an infant-safety assessment, and does not modify the local detection history, MQTT binary sensors or push notification rules. A model can miss a person or hallucinate. Do not use it to assess breathing, sleep safety or health.

## Supported providers

Choose an exact model identifier available on your account. A model may be text-only even if its provider supports images. API access, model availability, limits and billing are provider-specific.

| Provider setting | API implementation | Vision |
|---|---|---|
| `deepseek` | DeepSeek chat | `deepseek-flash` (V4.1 Flash); Pro metadata-only |
| `gemini` | Google Gemini generateContent | Model-dependent |
| `openrouter` | OpenRouter chat | Model-dependent |
| `openai` | OpenAI Responses or chat | Model-dependent |
| `codex` | OpenAI Responses | Model-dependent |
| `anthropic` | Anthropic Messages | Model-dependent |
| `commandcode-goat` | Command Code GOAT subscription catalog | Discovered per model |
| `commandcode` | Command Code general API (explicit model) | Model-dependent |
| `opencode` | OpenCode Console inference chat, Responses or Messages | Model-dependent |
| `opencode-go` | OpenCode Go subscription catalog | Discovered per model |
| `custom` | OpenAI-compatible chat, Responses or Anthropic Messages | Model-dependent |

Codex here means a model accessible through the OpenAI **platform API**, not the Codex CLI, an agent session, or a ChatGPT subscription login. No browser cookies, OAuth tokens or session extraction. Command Code and OpenCode each receive an isolated request session ID. For older or alternate OpenCode gateways, use a custom base URL.

Provider docs: [DeepSeek vision](https://api-docs.deepseek.com/guides/vision/), [Gemini](https://ai.google.dev/gemini-api/docs), [OpenRouter](https://openrouter.ai/docs), [OpenAI](https://platform.openai.com/docs/api-reference/responses), [Anthropic](https://docs.anthropic.com/), [Command Code](https://commandcode.ai/), [OpenCode](https://opencode.ai/docs/).

## Configure on the Docker host

After normal camera setup, update/build the repository once:

```sh
cd ~/momcozy-docker
git pull --ff-only origin main
docker compose up -d --build
```

Use the interactive setup helper (Python 3 on the host, standard library only). Keys are entered without echo; leave blank to reuse an existing key. These examples are alternatives, not mandatory; the exact model must be available to your account.

```sh
# DeepSeek Flash supports snapshots; save a camera region first
python3 configure_llm.py --provider deepseek --model deepseek-flash --camera nursery --vision

# Opt in to snapshot analysis; default crop uses your saved camera region
python3 configure_llm.py --provider gemini --model gemini-3.6-flash --camera nursery --vision

# OpenRouter: replace YOUR_MODEL with your selected vision-capable model slug
python3 configure_llm.py --provider openrouter --model YOUR_MODEL --camera nursery --vision

docker compose restart momcozy
```

The helper adds profiles to `config/llm.json` and writes separate mode-600 `config/llm-<profile>-key` files. The config directory is excluded from Git and Docker build context. Multiple profiles can coexist. Use `--profile` to assign a unique name, `--protocol messages` or `--protocol responses` for providers/models requiring those formats. Full-frame vision requires explicitly setting `--image-scope full`; otherwise save a crib region in the dashboard first. If no saved region exists, cropped vision fails closed. Existing metadata-only DeepSeek profiles remain metadata-only until you rerun setup with `--vision` (leave the key prompt blank to reuse your key). DeepSeek Flash snapshot requests use non-thinking mode to keep latency and output-token usage bounded.

For a locally running Ollama/LM Studio/vLLM-compatible service, set the appropriate local address and model:

```sh
python3 configure_llm.py --provider custom --profile ollama \
  --base-url http://192.168.0.50:11434/v1 --allow-insecure-local --no-key \
  --model YOUR_LOCAL_MODEL --camera nursery
docker compose restart momcozy
```

Only explicit private/loopback HTTP endpoints are accepted; HTTPS is the default. For self-hosted inference use a trusted LAN endpoint, never expose the unencrypted service publicly. Custom URLs are administrator-only settings, not tool input.

## Import your Command Code GOAT or OpenCode Go subscription

Instead of entering model IDs one by one, use a plan's API key to import its chat-capable models. Run one or both commands after updating the repository:

```sh
python3 configure_llm.py --provider commandcode-goat --camera nursery --vision
python3 configure_llm.py --provider opencode-go --camera nursery --vision
docker compose restart momcozy
```

You can also use `--provider commandcode` or `--provider opencode` with no `--model` to import the respective subscription. The GOAT import intersects the live Provider API model list with the [documented GOAT roster](https://commandcode.ai/docs/plans/goat) (86 chat models in the December 25, 2026 snapshot), excluding decision-only models and higher-tier-only models. Newly added GOAT models require a roster update; removed models are omitted when refreshing. The Go import uses the [Go model catalog](https://opencode.ai/docs/console/api/models) with your API key to discover the workspace's available Go models. It never loads the general pay-as-you-go catalog. Model type, supported request format and image capability are chosen from provider metadata; for GOAT, the documented model registry is a conservative fallback for missing image capabilities. Only models supporting JPEG input are offered snapshot mode when you enable `--vision`.

One mode-600 key file is shared by the models of each imported plan. At the key prompt, press Enter to reuse the corresponding default key if already configured, or enter the subscription key. Re-run the same command to refresh the catalog; this replaces the selected provider family's previous profiles (including legacy general API profiles) and disables its automatic schedules to avoid unexpected charges or image sharing. Other providers and their schedules are unchanged. No footage, metadata or inference requests are sent during discovery. The dashboard groups models under **Command Code GOAT** and **OpenCode Go**, with vision/metadata labels. Omit `--vision` for metadata-only setup; default vision scope is the saved camera region.

These imports select subscription models, not guaranteed free or unlimited inference. Check your provider's allowances and disable overage/credit fallback (OpenCode Go calls this **Use balance**) if you only want included usage. OpenCode Go is designed for coding-agent traffic; camera analysis may be unsupported or limited under its usage rules. Do not use it for this workload if the provider disallows it. The client identifies itself as Momcozy-MCP, not a coding agent. See [GOAT plan](https://commandcode.ai/docs/plans/goat) and [Go usage](https://opencode.ai/docs/console/go).

If you deliberately want a manual model on the general API, pass `--model` with `--provider commandcode` or `--provider opencode`. These are not plan-filtered imports.

## Use from dashboard or Hermes

Open your existing authenticated dashboard, select the camera, and use **AI analysis** to select a profile and run metadata or snapshot analysis. Snapshot calls require the consent checkbox every time. By default only one request runs at a time with a 15-second per-camera cooldown. The selected provider receives the request and can bill for it. No provider keys are returned to the browser or MCP client.

The existing authenticated MCP endpoint gains three tools when enabled:
- `list_llm_profiles(camera_id)`: available profiles, modes and schedule.
- `analyze_camera(camera_id, profile, mode="metadata", confirm_image=false)`: one inference request; snapshot requires explicit consent and `confirm_image=true`. Never set this true unless the user has approved sending an image.
- `get_latest_llm_analysis(camera_id)`: retrieve last result without paying for another request.

Hermes uses the same MCP server URL and bearer token configured for the existing integration. No separate LLM keys are needed in Hermes for these tools. Authentication authorizes the caller to invoke analysis; only give the MCP token to trusted clients. The LLM returns a short observation (visible/not_visible/uncertain/not_assessed) and explanation, no agent tools or camera control. A negative observation is not proof of absence. Metadata-only responses are always labeled not_assessed.

## Optional automatic analysis

For ongoing inference, explicitly opt in to a fixed interval (minimum 60 seconds). To avoid recurring charges leave this unset.

```sh
python3 configure_llm.py --provider gemini --model gemini-3.6-flash \
  --camera nursery --vision --automatic-interval 120 --auto-mode vision
# Leave key blank to reuse the saved key.
docker compose restart momcozy
```

This sends a cropped snapshot and local metadata every two minutes even when no one opens the dashboard. Set `--auto-mode metadata` for metadata only. Run the same profile setup without `--automatic-interval` to remove that camera's matching schedule, or edit `automatic` in the private configuration. Automatic errors do not trigger retries, change local alerts or stop the local detectors. Results are kept in memory only (latest per camera), not written to the database. Reload by restarting. Set `enabled: false` in `config/llm.json` and restart to disable everything.

## Data and limitations

Metadata mode sends recent person counts and current local activity states/scores, without camera IDs, device credentials, timestamps, images or audio. Vision adds one resized/re-encoded JPEG (saved region by default), with embedded image metadata stripped. It does not stream video or audio. No provider is contacted by default. External provider retention and usage are governed by that provider; OpenAI Responses requests set `store: false`, which is not a zero-retention guarantee. Even cropped nursery photos may contain sensitive details. If you want all camera data to remain on your LAN, select a self-hosted custom endpoint or leave BYOK disabled. This does not replace the existing general person, motion or cry-like audio detectors.

Provider request schemas, key isolation, vision consent, crop, and error handling are tested using synthetic inputs, not real footage or paid provider calls. Model availability and provider-specific behavior still require a live test with your own key.
