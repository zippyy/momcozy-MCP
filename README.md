# Momcozy MCP

Self-hosted, local-first camera streaming and MCP for the Momcozy BM04. The direct LAN HEVC transport breakthrough is verified on the owner's camera: eight consecutive reconstructed IDRs matched the official app byte-for-byte, and night-vision playback was clean. The repair is now automatically applied to the pinned Go dependency at container build time.

**Early hardware-tested transport / Docker preview.** Keep the ordinary baby monitor available. Do not use this project for infant safety, breathing, sleep position or medical decisions. Generic person detection is not an infant-specific detector.

## What runs in Docker

- Native Go Tuya 3.3 LAN bridge for each configured BM04, with the verified split-record repair. No Android, emulator, Frida, Momcozy app, cloud API session, or host Go/Python installation at runtime for the tested LAN path.
- FFmpeg snapshots from fresh HEVC keyframes, independent camera sessions, reconnect/backoff, and automatic container restart.
- Authenticated MCP Streamable HTTP at `/mcp`; local CPU person detection (configurable ONNX YOLO models), optionally scheduled per camera. Detections store metadata only. Optional dashboard timelapses store video locally only when started by an administrator.
- Persistent SQLite history: up to 500 recent person inference results and 1000 activity transitions per camera, including unavailable states. Results remain private on the host; the model cannot establish whether an infant is safe.

The image is built from this repository rather than requiring a published registry image. The build needs internet access to download base images, dependencies and the official model weights. Local inference uses local weights; no hosted AI service is needed. Optional BYOK inference provides configurable remote or self-hosted LLM analysis without changing the local detectors. Review third-party dependencies' and model weights' licenses before redistribution.

## Optional bring-your-own-key AI inference

Configure DeepSeek, Gemini, OpenRouter, OpenAI/Codex API, Anthropic, Command Code GOAT, OpenCode Go (subscription model imports), OpenCode Console, or a self-hosted compatible endpoint. The dashboard and MCP support metadata-only requests or explicitly enabled snapshot analysis, with optional scheduled requests. [Setup and privacy documentation](docs/llm.md).

## Optional Tailscale / ZeroTier remote access

Use existing host VPN clients or opt-in Docker profiles to reach BM04 cameras on remote routed private IPv4 subnets. The **Network & VPN** dashboard panel supports Tailscale authorization, ZeroTier network membership, subnet route controls, persistent per-camera Auto/Direct LAN/Tailscale/ZeroTier routing, route tests and persistent per-address dashboard/MCP access. The application stays unprivileged and only exposes authenticated endpoints on selected overlay interfaces; a legacy CLI relay is also available. Tailscale Serve can also provide private HTTPS. [VPN setup, site routing, and diagnostics](docs/vpn.md). Remote ICE/UDP streaming still needs real-camera validation at each site.

## Install on Proxmox or Apple Silicon

Use Docker Engine with Compose v2 inside a Linux host or VM with a bridged LAN interface:
- Proxmox: a Debian/Ubuntu **amd64** VM with its NIC bridged to the camera LAN or routed to it with permitted UDP traffic. Avoid installing application dependencies directly on the hypervisor.
- Headless M1 Mac: an **arm64** Linux VM using a bridged network interface and Docker Engine. macOS container networking is different; the Docker Desktop/NAT route has not been verified for this P2P protocol. Direct UDP reachability and the advertised local address matter.

Ensure each camera has a stable private IPv4 address. No router port forwards, public ingress, privileged container, or USB emulator access is needed for local operation. Optional Docker-managed VPN agents require host-network NET_ADMIN and /dev/net/tun in a dedicated Linux VM; the application itself remains unprivileged. Stop your previous experimental bridge if it is using port 8765 on the same host.

```sh
git clone https://github.com/zippyy/momcozy-MCP.git
cd momcozy-MCP
umask 077
mkdir -p config data
chmod 700 config data
printf 'PUID=%s\nPGID=%s\n' "$(id -u)" "$(id -g)" > .env
openssl rand -hex 32 > config/api-token
cp config.example.json config/cameras.json
chmod 600 config/api-token config/cameras.json
```

Copy the **existing authorized** per-camera credential JSON from your private setup. If you are deploying on another host, first transfer the file privately (e.g. SCP over SSH) to that host. Never put credentials, logs or real camera addresses in Git or Docker build arguments.

```sh
install -m 600 ~/.config/momcozy-mcp/lan-camera.json config/nursery.json
```

Edit `config/cameras.json` to replace `CAMERA_PRIVATE_IP` with the camera's actual private address. Camera IDs are local aliases, not cloud device IDs. Each credential file is private (mode 0600) and contains the previously obtained `device_id`, `local_key`, `p2p_password`, and `uid`. The service can use up to eight distinct configured cameras, with real-camera validation previously performed on individual LAN and routed cameras. A second camera requires its **own** credential file. Add a second entry with a unique alias, IP and file, e.g.:

```json
{
  "cameras": [
    {
      "id": "nursery",
      "ip": "CAMERA_ONE_IP",
      "credentials": "nursery.json",
      "codec": "hevc",
      "detection_interval": 15
    },
    {
      "id": "second",
      "ip": "CAMERA_TWO_IP",
      "credentials": "second.json",
      "codec": "hevc",
      "detection_interval": 15
    }
  ]
}
```

`detection_interval` is seconds (1–3600); use 0 for on-demand only. Start with one camera; validate playback before enabling additional cameras or continuous inference. For a faster transport-only build, set `INSTALL_AI=0` and `INSTALL_CRY=0` in `.env` and set detection intervals to 0. The full default build exports YOLO11 Nano, YOLO26 Small and YOLO26 Medium to ONNX at build time. YOLO26 Medium is the default. See [person detection quality and benchmarking](docs/person-detection.md) for model selection, crib regions and CPU tuning.

```sh
docker compose build
docker compose up -d
docker compose ps
docker compose logs -f momcozy
```

The service runs as the host user's numeric UID/GID, with the config directory read-only and the data directory writable. If your host user is root, use a dedicated non-root service account instead and ensure it owns those directories. First boot may take some time for connection negotiation and AI model loading.

## Verify the LAN stream

From the Linux Docker host (not an external device):

```sh
curl -fsS http://127.0.0.1:8765/status | python3 -m json.tool
```

If Python is not on the host, omit the pipe. Each configured camera gets a loopback port, starting at 8765. If a real listener occupies a default port, set a unique integer `bridge_port` (for example, 18765) on that camera in `config/cameras.json`, distinct from the MCP port, and recreate the container. Use that new port for direct stream tests; the dashboard, MCP and integrations follow the camera's configured port automatically. Restart preflight permits reuse after closed streaming connections but rejects live conflicting listeners. Check `connected`, increasing `video_units` and `keyframes`. These endpoints bind only to loopback and are not authenticated, so keep the host trusted. To test decoding without displaying or saving footage:

```sh
docker compose exec -T momcozy ffmpeg -nostdin -hide_banner -loglevel error \
  -xerror -err_detect explode -rw_timeout 10000000 -f hevc -framerate 25 \
  -i http://127.0.0.1:8765/video.hevc -an -t 15 -f null -
```

A clean exit and no decoder errors is a positive smoke test. Test with the Android emulator shut down and the normal phone app closed. Validate both daylight and night modes, both quality settings used by your camera, both cameras, and reconnects after a camera or network restart. The Docker health check is API liveness, not a guarantee of camera availability; query individual MCP camera status for readiness.

### Recover an individual camera

The supervisor checks each camera every five seconds. It gives initial connection
90 seconds, restarts an established bridge after 60 seconds without a fresh
stream, or after 90 seconds without keyframe progress even when raw packets still
arrive. Only that camera's child process is restarted; other cameras, VPN
clients, and host routes remain running. The authenticated camera status includes
`watchdog_restarts` and `last_watchdog_reason` (since the service started).
API health alone does not prove that a camera is streaming.

If a particular camera is stuck, request an isolated reconnect from the host:

```sh
docker compose exec -T momcozy python /app/docker_service.py --reconnect-camera nursery
docker compose exec -T momcozy python /app/docker_service.py --check-routes
docker compose logs --tail=50 momcozy
```

The first command uses the private local API/admin tokens without printing them;
a successful response acknowledges the restart request, not camera recovery.
The route check verifies TCP signalling and the route-selected UDP source, not
actual video packets. If a route, camera power or Wi-Fi is unavailable, restarting
the bridge cannot fix that underlying fault.

## MCP

Default URL: `http://127.0.0.1:8080/mcp`. Transport: Streamable HTTP, with `Authorization: Bearer <token>` using the private contents of `config/api-token`. No token in URLs or Git.

| Tool | Purpose |
| --- | --- |
| `list_cameras` | Per-camera connection, readiness and resolution/status |
| `get_camera_status(camera_id)` | Status for one camera |
| `get_snapshot(camera_id)` | Live JPEG from a fresh keyframe |
| `detect_person(camera_id)` | Local detection: count, confidence, normalized bounding boxes |
| `get_recent_detections(camera_id, limit)` | Bounded persistent history, newest first |
| `get_camera_activity(camera_id)` | Current person, motion and cry-like audio states |
| `get_recent_events(camera_id, limit)` | Recent activity transitions, metadata only |

The following verifies the endpoint and camera list without exposing the API token or footage:

```sh
docker compose exec -T momcozy python - <<'PY'
import json, os, pathlib, urllib.request
token = pathlib.Path("/config/api-token").read_text().strip()
url = "http://127.0.0.1:" + os.getenv("MOMCOZY_PORT", "8080") + "/mcp"
headers = {"Authorization": "Bearer " + token,
           "Content-Type": "application/json",
           "Accept": "application/json, text/event-stream",
           "MCP-Protocol-Version": "2025-03-26"}
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
def rpc(method, params, seq):
    request = urllib.request.Request(url, headers=headers, data=json.dumps(
        {"jsonrpc": "2.0", "id": seq, "method": method, "params": params}).encode())
    with opener.open(request, timeout=30) as response:
        return json.load(response)
rpc("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                   "clientInfo": {"name": "local-smoke-test", "version": "1"}}, 1)
print(json.dumps(rpc("tools/call", {"name": "list_cameras", "arguments": {}}, 2), indent=2))
PY
```

Configure your MCP client with the Streamable HTTP URL and bearer header. For a client on another machine, prefer an SSH tunnel from the client:

```sh
ssh -N -L 8080:127.0.0.1:8080 user@docker-host
```

Then use the same loopback URL in that client. If using a trusted TLS reverse proxy on another host, set `MOMCOZY_BIND=0.0.0.0` and `MOMCOZY_ALLOWED_HOSTS` to the exact approved HTTP Host values (including port if sent). Restrict access with the firewall, use TLS and preserve the Authorization header. Never expose the camera or MCP server publicly. Token changes require a service restart. A client that sends a snapshot to a remote model can transmit it outside your LAN; detection tools return metadata only.

## Web dashboard

Open `http://127.0.0.1:8080/` on the Docker host, or through the SSH tunnel documented above. If you changed the MCP port, use that port. Paste the existing private `config/api-token` into the unlock screen. It stays only in the browser tab's memory; locking or reloading the page clears it.

The dashboard displays camera aliases, stream readiness, resolution/FPS, recent person detections, and a fresh on-demand JPEG snapshot. Enable the optional 15-second refresh for a periodically updated preview (not continuous live video); refresh waits for the previous capture to finish. Each snapshot is decoded in memory. Detection history and images are accessible only with the existing bearer token; static page assets contain no private camera data. No third-party scripts, remote images, or CDNs are used. The dashboard does not modify camera firmware settings. It also includes **Live view**, **Timelapse**, and **Add camera** tabs. See [dashboard guide](docs/dashboard.md) for setup, limitations and playback.

When accessing it remotely, use [the optional VPN integration](docs/vpn.md), an SSH tunnel or a trusted HTTPS reverse proxy with the exact approved Host and the authorization header. Never expose the cameras or dashboard to the internet. A successful detection is not a safety assessment; errors remain distinct from zero detections.

## Motion, cry-like audio, Home Assistant and notifications

See [setup and integration guide](docs/integrations.md). The optional local activity workers use grayscale frame differences and a bundled CPU YAMNet audio classifier. Set up `config/features.json` from `features.example.json`, using your configured camera aliases. MQTT discovery and direct ntfy delivery remain disabled until you explicitly configure and enable them. The dashboard and MCP expose activity state and history. No audio or video is stored by these workers.

## Local AI

The default build prepares YOLO26 Medium, YOLO26 Small and the original YOLO11 Nano as CPU ONNX models. Select a trusted bundled or private local `.onnx` / `.pt` model with `MOMCOZY_MODEL`. Inference runs on CPU with telemetry sync disabled. Automatic person detection uses a continuously decoded latest-frame cache in memory; on-demand snapshots retain the one-shot fallback. Continuous detection stores metadata only in `data/detections.sqlite3`; back up or delete that private file when appropriate. No detections and detector unavailable are distinct states. The generic models have not been validated on infants or infrared scenes.

## Development / research

The original Android diagnostic path, stdio MCP server, and packet-comparison tools remain in the repo. See [transport research](research/README.md). To manually build the Go path outside Docker, use Go 1.26.2+ and apply the repair first:

```sh
cd lan
go mod download github.com/luukvisser/tuya-lan
python3 ../research/prepare_lan_repair.py --bridge-dir .
go mod tidy
go test github.com/luukvisser/tuya-lan -run '^TestBM04' -v
go test ./...
go run . --ip "$CAMERA_IP" --credentials "$HOME/.config/momcozy-mcp/lan-camera.json"
```

Never commit the patched dependency copy, credentials, local database, footage or diagnostic logs.

## Validation and limitations

- Verified on a real BM04: account authentication/device listing, direct LAN connection, corrected HEVC IDRs (8/8 identical), clean playback. Native app bridge and its JPEG snapshots were also confirmed earlier.
- Docker service: Python tests verify configuration, token authorization, MCP protocol/tool calls, image responses, stale stream rejection, and bounded metadata persistence. Build includes Go repair tests and bridge tests; CI is configured for amd64 and arm64 builds.
- **ARM64 Docker smoke test:** image built successfully on an Apple Silicon Mac; the non-root service, native bridge, and authenticated MCP listener started. FFplay recognized 1280×720 HEVC at 25 fps, and repeated local YOLO inference results were written to SQLite. Positive person detections were reported with confidence scores of 0.728 and 0.477, followed by zero-person results. A longer decoder error check is still needed; this is not evidence of infant detection or safety.
- **Pending:** amd64 Docker hardware test, standalone test with all other bridges/emulators stopped, clean full-quality stream comparison; extended uptime; simultaneous cameras, new motion and cry-like audio workers on real BM04 media, actual MQTT/Home Assistant, Hermes and ntfy integration delivery, new dashboard enrollment, live view and timelapse workflows on real cameras, infant-specific model assessment, and recovery after camera power loss. Do not treat the preview as a production monitor.

## Extended monitoring

See [the monitoring guide](docs/monitoring.md) for full-quality video/audio, recording policies, scheduled timelapses, camera settings, optional Tuya temperature/PTZ, Home Assistant telemetry and new MCP tools.

### Native iOS companion

Build and installation: [Nursery Monitor for iOS](ios/README.md). Includes a native SwiftUI camera grid, AVPlayer HLS, activity, recordings, optional telemetry and controls, and VPN-aware connection.
