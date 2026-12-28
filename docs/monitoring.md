# Extended monitoring, recording and camera controls

Update an existing installation without replacing the private files in config/ or data/:
```sh
cd ~/momcozy-docker
git pull --ff-only origin main
docker compose up -d --build momcozy
docker compose logs --tail=60 momcozy
```
Keep the existing VPN and camera-routing services running. If the browser is using an
old tab, reload the dashboard. Administration uses the existing separate
`data/vpn-admin-token`; ordinary viewing uses `config/api-token` as before.
Do not expose the raw bridge ports or tokens to the internet.

## Live video

The low-bandwidth multi-camera JPEG grid remains unchanged. Each tile offers
Full quality and (when PCM audio is ready) With audio. The backend transcodes
the HEVC bridge to H.264 constrained-baseline at up to 720p/30 fps with optional
AAC. The player uses browser Media Source Extensions; HTML video controls,
fullscreen and PiP depend on browser support. Audio starts muted. The raw
streams have separate connections and no shared timestamps, so audio/video
sync is approximate. Two concurrent full-quality streams maximum, one per
camera. Closing the player releases the FFmpeg process. The JPEG grid is a
fallback for unsupported browsers. Mobile browsers can install the web app
where manifest-based installation is supported; there is no offline camera cache.

## Recordings

Choose a camera, open **Recordings**, and unlock administration. Recording
defaults to off. Event clips use a short in-memory metadata queue and disposable
local segment buffer; continuous mode saves closed 10-second segments.
Set pre/post event capture, selected event types, and retention (1–168 hours).
Boundaries are approximate to a segment, and media loss/reconnects can create
gaps. Enable audio only if you want audio recorded. All files stay in
`data/recordings`. Limits: 2 active recording cameras, 512 MiB per camera,
2 GiB total archived clips, at most 500 archived clips, minimum free disk
reserve of 256 MiB; the oldest completed clips are pruned. Temporary capture
buffers and timelapses occupy additional space. No guarantee of a minimum
retention duration when these limits are reached. Use the timeline to play,
download or delete clips. No frame is sent to a provider by recording alone.

Optional daily timelapses use a UTC time, the existing timelapse frame/storage
limits and local MP4 encoding. They start only while the server is running;
missed schedules aren't backfilled. Timelapse retention defaults to 0 (keep);
if enabled it applies to **all** completed/failed/interrupted timelapses for the
selected camera, including previously manual ones.

Event AI verification is independent of recording. Choose an existing BYOK
profile and metadata or vision. A vision profile must allow image uploads and
the existing region rules still apply. Request limits and cooldowns apply;
there are no automatic retries. Explicitly opt in before enabling; paid remote
inference may send private baby-camera observations to the chosen provider.
Verification is supplemental and does not suppress local alerts.

## Temperature and PTZ — optional, requires authorization and hardware validation

The media bridge alone does not provide verified sensor/control datapoints.
This release implements a separate authorized **Tuya IoT cloud project**
adapter, not automatic login to the Momcozy OEM account. Your Tuya project must
already have legitimate access to the specific BM04 device ID used by the
existing camera credential file, and the project region and API permissions
must be correct. The OEM account may not be linkable to a standard Tuya project.
If authorization cannot be established, these functions remain unavailable;
LAN media, local detections and recording continue unaffected.

1. Copy the example to a private config file using the installation owner:
   `umask 077; cp tuya-project.example.json config/tuya-project.json; chmod 600 config/tuya-project.json`.
2. Edit the file locally with your authorized Tuya cloud project Access ID and
   Access Secret, region (`us`, `us-east`, `eu`, `eu-west`, `cn`, `in`),
   and the enrolled camera aliases. Do not use your Momcozy password here.
   Start with `allow_controls: false`.
3. Restart only the Momcozy service. Open **Settings**; temperature is read
   from the device status using the specification's explicit scale and unit.
   If more than one standard temperature code is reported, select a code
   from the spec by setting `temperature_code` for that camera. No values are
   guessed. The dashboard displays °C and °F, retrieval time (not the actual
   sensing time), local history (one sample per five minutes, up to seven days).
   Failed/stale readings display unavailable, not zero.
4. Only after independently confirming device access and standard PTZ
   capability, set that camera's `allow_controls: true` and restart. Unlock
   administration. Direction buttons appear only when `ptz_control` supports
   the direction and `ptz_stop` is reported Boolean. Each command is a short
   pulse (~400 ms plus cloud latency) followed by a stop, including on failure.
   A cloud acknowledgement does not prove the camera moved/stopped. Keep the
   original vendor monitor available and test with a clear camera area first.
   Night-vision mode is shown only for the documented standard enum. Mechanical
   zoom and talkback are not implemented; no unverified numeric commands are sent.

MCP: `get_camera_telemetry`, `get_temperature_history`,
`get_camera_recordings` read metadata only. Existing MQTT configuration now
publishes a Home Assistant temperature sensor in Celsius when a configured
project provides a reading; stale/failed readings become unavailable. MQTT
binary sensors and push notification support remain unchanged.

## Camera settings and backups

Settings allows display name, private IP, enable/disable, inference interval,
per-camera person confidence, motion threshold, cry confidence and feature
flags. Changes are stored as a private overlay in `data/camera-overrides.json`
and take effect with `docker compose restart momcozy`. The original camera
config, device credentials and history are preserved. To re-enable, select
the disabled camera in Settings. A changed IP may require a new explicit
Network & VPN camera-route test. Enrollment still imports an existing authorized
BM04 credential JSON. The Momcozy account inventory API was previously
demonstrated, but the full local P2P credentials were not available from it;
automatic enrollment with email/password is not yet an implemented path.

For a backup, stop the service while copying both config/ and data/ to a
private encrypted backup, preserving file ownership and permissions. Optionally
put the data volume on a local or NAS-backed filesystem that supports SQLite
locking and atomic rename; prefer local disk for live databases. Resource
usage is visible in Settings. Never commit private configuration/recordings.

On the previously observed Proxmox host, Tailscale accepted an overlapping
192.168.48.0/23 subnet route and captured the local DNS gateway. If
`ip -4 route get 192.168.48.1` shows tailscale0 despite eth0 having the local
connected subnet, the previously tested narrow exception is:
```sh
ip -4 rule add priority 5000 to 192.168.48.1/32 lookup main
getent hosts github.com
```
Check for an existing identical rule first and don't apply this example to a
different host without checking its actual gateway. Persist it using the host
network configuration if needed. This update does not mutate host routing or
enable an exit node.

## Limitations

This is a supplemental monitoring tool, not a medical or infant safety monitor.
Person/cry classifications can miss events, especially in low light or when
the infant is small/occluded. No inference establishes breathing, sleep safety
or absence. Retain the original baby monitor and supervision. See [native iOS companion](../ios/README.md) for supported mobile features.
Vendor two-way audio, mechanical zoom, account-only zero-touch enrollment,
RTSP/ONVIF service, Talli synchronization and automatic cross-overlay failover
remain follow-up work. No BM04 hardware or full Docker build was available to
the development environment for this release; test on one camera first.
