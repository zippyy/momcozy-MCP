# Momcozy MCP

Experimental, self-hosted MCP interface for the Momcozy BM04 baby monitor. The currently proven video path reads complete HEVC packets from the already-authenticated Momcozy Android app on an authorized development emulator. A separate standalone Tuya LAN implementation is being researched; it connects successfully but does not yet deliver usable video on BM04.

**Do not use this as a replacement for a baby monitor, or for infant safety, breathing, sleep-position or medical decisions.** Person detection is a generic object detector, not an infant-specific model.

## Deployment target (roadmap — not available yet)

The finished service must run unattended from a self-contained Docker Compose deployment on both **`linux/amd64` (Proxmox)** and **`linux/arm64` (headless Apple Silicon Mac using a Linux container runtime)**. Android, Frida, Android Studio and an interactive Momcozy app must not be runtime requirements. The native app bridge above is a temporary research/validation tool only.

Acceptance criteria:

- Direct, reliable video ingestion for both registered BM04 cameras; local LAN is preferred. If a cloud-assisted connection is necessary, document that dependency and make it explicit to the operator.
- One image/Compose deployment, with all runtime dependencies and FFmpeg included; no manual Python or Go installation on the host.
- Persistent per-camera configuration, model weights and event metadata in volumes. Secrets are mounted locally, not baked into an image or committed.
- Isolated streams, automatic reconnect/backoff, health/readiness checks that reject corrupt or stale video, and restart on host reboot.
- Continuous opt-in local detection, with the existing on-demand MCP tools and future authenticated remote MCP access for clients such as Hermes. No default internet exposure or footage uploads.
- Multi-architecture CI builds and smoke tests, plus verified real-camera playback and an extended run on at least one of the target hosts before calling the product deployment-ready.
- For Proxmox, prefer a small Linux VM with a bridged NIC rather than installing application dependencies directly on the hypervisor. Verify KCP/UDP reachability from the Mac's Linux container VM too.

Standalone LAN video integrity is the current gating issue. Do not deploy this as a replacement for the existing monitor; detections and availability checks are supplemental.

## Current status

| Component | Status |
| --- | --- |
| Momcozy email/password authentication and device list | Verified on the owner's account; session and authentication artifacts remain private |
| Tuya 3.3 LAN authentication | Verified on BM04 |
| Native HEVC bridge | Live playback verified, 1280x720 at 25 fps observed |
| MCP snapshot | Live JPEG verified |
| Local person detection | Implemented, hardware/model validation pending |
| Headless Go LAN video | Experimental; IDR fragmentation removes a real data byte per full fragment |
| Audio and multiple cameras | Not supported by native bridge yet |
| Continuous AI events, cry/motion, Docker/Proxmox service | Planned, not implemented |

## Run the working native bridge on macOS

Prerequisites: Python 3.12, FFmpeg (for example Homebrew), an Android Studio AOSP ARM64 development emulator with the Momcozy app installed and signed into your own account, and Frida server running in the emulator. Keep **one** of your BM04 live views open and foregrounded. The Frida client and server must have matching versions (17.32.3 in the verified setup).

```sh
git clone https://github.com/zippyy/momcozy-MCP.git
cd momcozy-MCP
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt -r requirements-native.txt
.venv/bin/python -m unittest -v test_native_bridge test_local_mcp
.venv/bin/python native_bridge.py
```

If Frida already has its own virtual environment, use that environment's Python to run `native_bridge.py` instead. Stop any previous Go bridge on port 8765 first. In another terminal:

```sh
curl -fsS http://127.0.0.1:8765/status | python3 -m json.tool
ffplay -f hevc -framerate 25 -i http://127.0.0.1:8765/video.hevc
```

The HTTP stream is video only, binds to loopback, does not record, and keeps at most four stream viewers. The app connection may use its normal LAN or cloud-assisted route. If you switch cameras or restart Momcozy, restart this bridge. Keep the ordinary baby monitor available. Never expose the endpoint to the internet.

## MCP server

In the repository directory, with the native bridge still running:

```sh
.venv/bin/python - <<'PY'
import local_mcp
print(local_mcp.bridge_status())
print('JPEG snapshot bytes:', len(local_mcp.snapshot()))
PY
```

The MCP server runs over stdio. Configure a local MCP client with this command and argument (replace the path with the actual absolute clone path):

```json
{
  "mcpServers": {
    "momcozy-local": {
      "command": "/absolute/path/to/momcozy-MCP/.venv/bin/python",
      "args": ["/absolute/path/to/momcozy-MCP/local_mcp.py"]
    }
  }
}
```

Tools:

- `get_local_camera_status`: status JSON, not a safety assessment.
- `get_snapshot`: one JPEG from the current camera, on request. **A remote MCP client or model may transmit the image outside your machine.**
- `detect_person`: optional on-demand, local COCO person count and normalized bounding boxes. The generic model is not validated for infants.

## Optional local AI

```sh
.venv/bin/pip install -r requirements-ai.txt
mkdir -p "$HOME/.config/momcozy-mcp/models"
(
  cd "$HOME/.config/momcozy-mcp/models"
  /absolute/path/to/momcozy-MCP/.venv/bin/python - <<'PY'
from ultralytics import YOLO, settings
settings.update({'sync': False})
YOLO('yolo11n.pt')
PY
)
export MOMCOZY_PERSON_MODEL="$HOME/.config/momcozy-mcp/models/yolo11n.pt"
.venv/bin/python - <<'PY'
import local_mcp, json
print(json.dumps(local_mcp.detect_person(), indent=2))
PY
```

Download only a trusted official model. The model file is not in Git. To enable detection for a stdio MCP client, set `MOMCOZY_PERSON_MODEL` in the server process environment to the full local model path. Detection runs on CPU and returns metadata, not images. It is on demand, not a background alert system. No hosted inference is required.

## Experimental standalone LAN research

See [LAN investigation](research/README.md). The Go bridge source is in `lan/`, with a separately configured private camera address and credentials. This path is not suitable for snapshots or detections yet; the native bridge is the recommended development path.

## Privacy

This repository includes no account passwords, local keys, P2P passwords, device identifiers, private camera addresses, session tokens, APKs, video, or captured diagnostic logs. Keep any credentials and media outside the clone. The reusable credential observer is a template requiring your own IDs. Use only cameras/accounts you own or have permission to access. Keep diagnostic logging private. See `.gitignore` for additional protection (not a substitute for reviewing commits).

## Verification

Native bridge tests cover stream joining, keyframe gating, overflow handling, and a loopback status endpoint using synthetic packets. The MCP tests mock stream snapshots and unavailable-service handling. Live playback and JPEG capture were verified separately on a BM04; the native paths were confirmed by the owner. The experimental Go path requires Go 1.26.2+ and a network-enabled environment for dependency resolution (`go mod tidy`). It is not represented as a working video solution.
