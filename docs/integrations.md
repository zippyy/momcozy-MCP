# Activity detection and integrations

This is an experimental, supplemental monitor. It is not a medical, breathing, or infant-safety device. Motion can include camera movement and lighting changes. The generic YAMNet audio classifier can miss or misclassify cries, speech and other sound. An unavailable sensor is not a negative observation. Keep your normal monitor available; push delivery may be delayed or fail.

## Upgrade and enable motion/cry

The existing `config/cameras.json`, credentials, API token and detection database remain untouched.

```sh
git pull --ff-only origin main
umask 077
# Only initialize once; keep your configuration on later upgrades.
test -e config/features.json || cp features.example.json config/features.json
chmod 600 config/features.json
docker compose up -d --build
```

Edit `config/features.json` before starting if your camera alias is not `nursery`. Example:

```json
{
  "cameras": {
    "nursery": {"motion": true, "cry": true},
    "second": {"motion": true, "cry": false}
  },
  "motion": {"changed_fraction": 0.035, "pixel_delta": 20},
  "cry": {"confidence": 0.45},
  "mqtt": {"enabled": false},
  "ntfy": {"enabled": false}
}
```

Only include configured cameras; a missing alias or feature flag disables that worker. Recreate the container after configuration changes. Motion reads the camera's existing direct LAN video at two analyzed grayscale frames per second, ignores the top tenth (timestamp area), and compares successive 160×90 frames. Cry reads raw camera PCM from the local bridge, converts to 16 kHz mono float audio, and classifies 0.975-second windows. Both require two consecutive positive samples and three negatives to clear. Person state comes from existing YOLO results. No camera frames or audio samples are written to disk. The classifier's output score is not a calibrated probability of infant distress.

- The default image installs the CPU LiteRT runtime and downloads the official Google MediaPipe YAMNet model at build time. The build runs a model/label/zero-input smoke check, so an unexpected model format fails the build rather than silently using the wrong class. Set `INSTALL_CRY=0` in `.env` to omit that model; enable only motion/person if necessary.
- YAMNet: [Google Audio Classifier](https://developers.google.com/edge/mediapipe/solutions/audio/audio_classifier), [TensorFlow YAMNet](https://www.tensorflow.org/hub/tutorials/yamnet), [AudioSet ontology](https://research.google.com/audioset/). Review model and label licensing before redistributing. Class labels derive from AudioSet. LiteRT uses the official `ai-edge-litert` package.
- If cry state stays unavailable, first verify nonzero audio units, sample rate, channels and recent audio in the local bridge status. Audio decoder correctness and real-life cry classification still need BM04 hardware validation. Do not synthesize or provoke an actual infant cry to test. Use ordinary ambient activity and appropriately sourced evaluation audio if desired.
- Activity metadata (transitions only) is bounded to 1000 records per camera in `data/activity.sqlite3`. Current states reset to unknown on restart and expire if no recent usable sample arrives. Historical events aren't replayed as alerts.

Open the dashboard at `http://127.0.0.1:8080/` and unlock with the existing token. The **Activity** section shows states, different scores (motion changed-pixel percentage vs cry/person classifier score) and transition history.

## Home Assistant

Requires your own MQTT broker and the Home Assistant MQTT integration connected to it. The optional MQTT publisher advertises three binary sensors per configured camera: Person detected, Motion, and Cry-like audio. It publishes state and availability only, never images or audio. Disabled, unobserved or stale sensors are marked unavailable; a service last will handles unexpected disconnection. Discovery uses Home Assistant's MQTT binary sensor schema.

1. Create a dedicated broker user with permission to write `homeassistant/binary_sensor/momcozy_*/config` and `momcozy/momcozy/#` (adjust prefixes to your setup and use broker-appropriate ACL syntax).
2. Store the broker password in `config/mqtt-password` using a private editor and set mode 0600. Do not use your Home Assistant administrator password.
3. In `config/features.json` change the MQTT section to match your broker:

```json
{
  "enabled": true,
  "host": "MQTT_BROKER_HOST",
  "port": 8883,
  "tls": true,
  "instance": "momcozy",
  "discovery_prefix": "homeassistant",
  "username": "momcozy",
  "password_file": "mqtt-password"
}
```

Use TLS with a trusted certificate where possible. If your trusted, isolated LAN broker explicitly uses plaintext MQTT, set port 1883 and `tls: false`; passwords and metadata are not encrypted in that mode. TLS certificate verification is not disabled. If the broker requires a private CA, add that CA to the image's trust store via a custom build rather than turning off verification. No actual network connection is attempted while `enabled` is false.

```sh
docker compose up -d --force-recreate
docker compose logs -f momcozy
```

Look for `Home Assistant MQTT connected`, then in Home Assistant go to Settings > Devices & services > MQTT. The discovered device name is the camera alias, and each sensor has its own state and availability topics. If you remove a camera or change the instance identifier, remove its old retained discovery entries via your broker/HA administration. Use a unique instance per Docker deployment.

Create an automation in Home Assistant to send a notification using the mobile app integration. Select the discovered cry-like audio sensor and trigger only on a transition to `on`. Example (replace entity and notify action with the actual names shown in your Home Assistant):

```yaml
alias: Momcozy possible cry notification
triggers:
  - trigger: state
    entity_id: binary_sensor.nursery_cry_like_audio
    to: "on"
actions:
  - action: notify.mobile_app_YOUR_PHONE
    data:
      title: Momcozy
      message: Possible cry-like audio detected. Check the camera.
mode: single
```

Use an automation cooldown or rate limit in Home Assistant if desired. No automation is automatically installed or enabled. A detected cry is not a reliable emergency signal.

Reference: [Home Assistant MQTT discovery](https://www.home-assistant.io/integrations/mqtt/), [MQTT binary sensor](https://www.home-assistant.io/integrations/binary_sensor.mqtt/).

## Hermes Agent

Hermes uses the existing authenticated Streamable HTTP interface. For a Hermes host other than the Docker host, use an SSH tunnel (or trusted HTTPS reverse proxy), not an exposed public endpoint.

```sh
ssh -N -L 8080:127.0.0.1:8080 user@docker-host
```

In Hermes' private `~/.hermes/.env`, set `MCP_MOMCOZY_API_KEY` to the contents of the Docker installation's `config/api-token`. Keep the file mode 0600 and do not post the token. Add to the existing `mcp_servers` mapping in `~/.hermes/config.yaml` (do not overwrite other servers):

```yaml
mcp_servers:
  momcozy:
    url: "http://127.0.0.1:8080/mcp"
    headers:
      Authorization: "Bearer ${MCP_MOMCOZY_API_KEY}"
    tools:
      include:
        - list_cameras
        - get_camera_status
        - get_camera_activity
        - get_recent_events
        - get_recent_detections
      resources: false
      prompts: false
```

A Dockerized Hermes service needs a reachable endpoint in its own network namespace; a tunnel on the host's loopback is not automatically reachable from another container. Use a trusted internal TLS endpoint if necessary. The example excludes the snapshot and on-demand inference tools, so Hermes normally receives metadata only. The bearer token itself still grants normal service access; the client-side allowlist is not a server authorization boundary. A remote model may receive any metadata returned to it. Use a trusted local model if you want all analysis to stay on your LAN.

Reload/restart Hermes and ask it to list Momcozy cameras and summarize recent activity events. This is request-response MCP, not streaming MCP event subscription; automatic alerts use MQTT/ntfy.

Reference: [Hermes MCP configuration](https://github.com/NousResearch/hermes-agent/blob/main/apps/docs/content/en/user-guide/features/mcp.md), [Hermes tool filtering](https://github.com/NousResearch/hermes-agent/blob/main/apps/docs/content/en/reference/mcp-config-reference.md).

## Direct push notifications (ntfy)

This is independent of Home Assistant. Configure a trusted HTTPS ntfy server and a private access-controlled topic, subscribe your phone to that topic, and create a token authorized to publish to it. On iOS, your server and app must also support working push delivery; verify it using an actual test. Keep the topic private.

Store the token in `config/ntfy-token`, mode 0600. Set the following in `features.json`:

```json
{
  "enabled": true,
  "url": "https://ntfy.example.com/private-topic",
  "token_file": "ntfy-token",
  "events": ["cry", "motion"],
  "cooldown_seconds": 120
}
```

The URL must use HTTPS, without a query string or embedded credentials. Event options are `person`, `motion` and `cry`. Only selected rising transitions produce messages. The default 120-second cooldown is per camera/event type; a sustained event does not keep sending repeated alerts. The queue and cooldown are in memory and reset at restart. Push is best-effort: a delivery failure is logged without disclosing the URL or token; there is no guaranteed retry. The message contains the selected event type and your local camera alias, not footage, audio, device IDs or keys. If using a third-party ntfy service, those metadata leave the LAN.

Once you have enabled and recreated the container, generate a harmless motion event near the camera and verify your phone receives the configured message. Cry events should not be relied on for safety. For an alternative, use the Home Assistant mobile-app automation above.

Reference: [ntfy publishing and access tokens](https://docs.ntfy.sh/publish/).

## Validation

Synthetic tests cover feature configuration, motion fractions, hysteresis, activity persistence, stale/unavailable state, MQTT discovery payloads and notification filtering/rate limiting; HTTP tests cover the bearer-protected activity endpoints. New live motion/audio workers, MQTT broker discovery, Hermes connection and phone delivery must be tested on your installation. Original ARM64 direct video and positive person detections have already been verified.
