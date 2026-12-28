# Nursery Monitor for iOS

A native SwiftUI companion for the Momcozy MCP server. Requires iOS/iPadOS 26.0 or later, built with Xcode 26 or newer.
The native SwiftUI tab bar uses the system appearance (including Liquid Glass),
with adaptable sidebar navigation on iPad. Camera detail switches between a
vertical layout and side-by-side video and telemetry/controls at 680 points of
available width; larger accessibility text keeps the vertical layout. Resizing
does not replace the live player view. No WebView or vendor app/emulator is
needed at runtime. Actual Duo hardware behavior (including folding/unfolding)
requires device testing; this does not claim a dedicated external-display API.

## Server update

Preserve private configuration and data:
```sh
cd ~/momcozy-docker
git pull --ff-only origin main
docker compose up -d --build momcozy
```

The native application uses the existing authenticated dashboard API and the new
short-lived HLS API. Enable access to your server's dashboard through the LAN
or VPN panel. Use the **server** address (not camera IP), including the port.
For example, your configured Tailscale IPv4 address with `http://...:8080`.
HTTPS with a trusted certificate is recommended. HTTP requires explicit opt-in
and private/CGNAT IPv4 addresses; use it only on a trusted LAN/encrypted VPN.
Do not expose this baby-camera service directly to the public internet.

Copy the viewing token from `config/api-token` locally. Optional admin access
uses `data/vpn-admin-token`. Enter these in the app; never share or commit
tokens or the camera credential JSON. Connection information is device-only
Keychain data. Normal API requests refuse HTTP redirects.

## Build and install

In GitHub Actions, choose **Native iOS app** and download the
`NurseryMonitor-unsigned-ipa` artifact from a successful run. Extract the IPA
from the artifact ZIP, sign it using your own authorized signing method, and
install it. An unsigned IPA is not directly installable. No Apple signing
certificate or provisioning profile is stored in the repo.

On a Mac with Xcode 26 or newer:
```sh
brew install xcodegen
cd ios
xcodegen generate
open MomcozyMonitor.xcodeproj
```
Select your own signing team and a unique bundle identifier if necessary.
Build/run on your iPhone, or use the scheme's tests in an iOS 26+ simulator. CI checks both iPhone and iPad simulator targets and verifies the IPA minimum OS is 26.0.

## Features and boundaries

- A low-bandwidth adaptive live preview grid; tap a camera for native AVPlayer
  H.264/AAC HLS. Select audio before starting full-quality live. Preview and
  native live visibly distinguish unavailable media. Closing the player
  releases the playback session. Standard HLS has several seconds of latency.
- Camera activity (motion, crying, person) and recent event list; optional BYOK
  model analysis uses the server profiles and explicitly confirms remote
  metadata or image disclosure. No external inference is automatic from iOS.
- Locally stored clip playback and timelapse browsing, start and finish with
  admin access. Media downloads use protected temporary local files, removed
  when leaving playback or next launch. Server data remains on the server.
- Temperature and history only when the configured server has verified readings;
  PTZ/night vision only when capabilities and admin authorization exist.
- Camera route tests, explicit per-camera LAN/Tailscale/ZeroTier preference,
  enrollment by importing existing authorized credential JSON from Files.
  No automatic vendor account login or camera reset.
- Existing server-side Home Assistant/ntfy integration remains available.
  No native APNs registration, background audio, PiP or talkback in this release.

HLS ticket issuance requires the normal bearer token; each random playback
ticket permits only one existing camera's generated media. Tickets live in
memory, expire after 75 seconds without media requests or 12 hours total, and
are invalid after service restart. They are canceled on normal player close.
Two full-quality sessions total, one per camera, shared with the browser;
FFmpeg creates a small, rotating temporary segment window. The server's
access logs are disabled; if using a private reverse proxy, disable access
logging for `/api/mobile/hls/` so playback tickets aren't retained. Don't share
media URLs. TLS/overlay privacy still matters. A/V sync remains approximate
because the camera video and PCM paths have independent clocks.

Keep the original baby monitor available: not validated for medical/infant
safety, presence, breathing, or sleep decisions.
