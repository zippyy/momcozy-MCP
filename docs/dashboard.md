# Live view, camera enrollment and timelapse

Update an existing installation:

```sh
cd ~/momcozy-docker
git pull --ff-only origin main
docker compose up -d --build momcozy
```

Keep your existing config, data, and VPN profiles. The new app reads original
`config/cameras.json` and additional dashboard-enrolled cameras. Do not copy the
example over your own settings. The update restarts the application briefly.

Open the dashboard at http://127.0.0.1:8080 (or your configured private VPN
address). Unlock with your existing API token. For enrollment or recording
management, also unlock with the admin token in `data/vpn-admin-token` on the
Docker host. Never send either token over an untrusted connection. Use a
trusted private VPN or TLS. Both tokens remain in the current browser tab.

## Add camera

1. Open **Add camera** and enter the admin token.
2. Either enter the camera's known private IPv4 address or scan a specific
   private /24 to /30 subnet (for example, 192.168.80.0/24) that you administer.
   Discovery checks TCP 6668 only, and results are candidates, not verified BM04
   devices. It uses the container's current routes and does not install routes.
3. Choose a unique camera alias and import the camera's own previously obtained
   credential JSON with `device_id`, `local_key`, `p2p_password` and `uid`.
   This is not automatic credential retrieval, cloud login or Wi-Fi pairing.
4. Set the route (Auto, Direct LAN, Tailscale or ZeroTier), codec (HEVC for BM04),
   person detection interval, and optional motion/cry detection. Explicit route
   selection requires the existing camera-routing service. The route test
   exercises current OS routing, not the proposed route or UDP video.
5. Add the camera, then confirm actual media in Live view. A successful import
   does not prove that the credentials or live video work. New bridge sessions
   reconnect automatically. Up to eight unique cameras are supported in total.

The enrollment is saved atomically in `data/enrolled-cameras/<alias>.json`,
mode 0600 in a mode 0700 directory, and launches without restarting other
cameras. Preserve the data directory during upgrades and back it up securely.
Never commit credential files. Existing statically configured cameras remain
unchanged; dashboards do not automatically remove cameras. If adding a
camera fails after saving its record, restart the app before retrying to
avoid duplicates. If the route preference was not saved, set it in Network & VPN.

## Live view

Choose **Live view** to see all enrolled/configured cameras in a responsive
grid. It requests fresh JPEG frames from each independent local decoder, up to
approximately 6 frames per second per camera; actual rate depends on CPU,
network latency, and media availability. Pausing or leaving the tab stops
browser polling and the live-only decoder can idle; detection workers continue
independently. A lost stream shows Waiting instead of a frozen photo.

This is a video-only preview, not a full-frame-rate synchronized A/V player.
No live footage is stored by the viewer, and no image is forwarded to a cloud
service by this feature. On remote VPN links, opening fewer cameras or pausing
the grid reduces bandwidth/CPU.

## Timelapse

Select a camera, unlock admin access, open **Timelapse**, choose a sampling
interval (5–300 seconds), recording duration (1 minute–24 hours), and playback
rate (1–30 fps). The estimate helps select a combination under the 1,440-frame
limit. Start recording; recording continues on the server even if the browser
is closed. Click Finish to end early. The service counts skipped samples and
never fills in missing moments with old snapshots.

The worker encodes a silent 960x540 H.264 MP4. Completed files can be played or
downloaded in the dashboard. Delete recordings manually when no longer needed.
The service supports at most two active jobs, one per camera, 50 saved jobs,
and a conservative 1 GiB storage budget including capture and encoding space
(128 MiB each per phase per recording). Unfinished jobs after restart are
marked interrupted and temporary frames are removed; completed files persist.
No periodic uploads or automatic recording are enabled.

Recordings and metadata are in `data/timelapses/`, separate from the metadata
database. They are accessible only with the application bearer token. Starting,
finishing or deleting requires the admin token. Anyone who has the API token
can view/download completed clips. Treat them and any backups as sensitive.
Existing optional BYOK inference is separate from recording and may send
snapshots to the configured provider if allowed.

These tools are supplemental household monitoring, not a validated infant
safety or medical monitoring system. Keep the regular baby monitor available.
