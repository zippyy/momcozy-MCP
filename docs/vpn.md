# Tailscale and ZeroTier: remote cameras and remote dashboard/MCP

There are two independent uses of the overlay:

1. **Camera ingress:** the Docker host connects to a BM04 on a remote routed private IPv4 subnet.
2. **Dashboard/MCP access:** an authorized VPN peer connects to the encrypted overlay address of the Docker host. The browser and MCP still require the application's bearer token.

Use either or both VPNs. No public port forwarding, exit node, SOCKS proxy, camera cloud stream or Tailscale Funnel is required. The raw HEVC/audio bridge remains on 127.0.0.1 only, never forwarded by the VPN dashboard relay.

## Dashboard configuration (recommended)

On a dedicated Linux Docker VM, launch the managed clients you want once. This requires shell access because the dashboard cannot start privileged network containers itself.

```sh
cd ~/momcozy-docker
git pull --ff-only origin main
docker compose --profile tailscale --profile zerotier up -d --build
```

Omit either profile if you only use one. Persist profiles in your private `.env` with `COMPOSE_PROFILES=tailscale,zerotier` if you want both on every Compose restart. An existing native client must **not** be duplicated by a managed profile.

Open the local dashboard, unlock it with `config/api-token`, then select **Network & VPN** in the sidebar. The panel shows native/managed status and actual assigned overlay IPv4 addresses. Unlock VPN settings with the separate, automatically generated token:

```sh
cat data/vpn-admin-token
```

Keep this token private; it is not a Tailscale or ZeroTier key. It is held in the dashboard tab only until the dashboard is locked or closed. The regular API/MCP bearer token alone cannot change networking. Only the managed containers accept membership changes: the dashboard doesn't get Docker socket access, native daemon admin sockets, the host filesystem or VPN identity volumes. Narrow per-provider Unix control sockets support only the listed actions.

- **Tailscale:** click Connect / authorize, follow the private Tailscale login link, then refresh. Accept approved subnet routes if needed. Log out revokes this managed node's session.
- **ZeroTier:** enter the 16-digit network ID and click Join; approve the displayed node in your controller, then refresh. Managed routes can be toggled per network. Joining disables default, global and DNS acceptance. Leave removes membership.
- **Dashboard & MCP access:** select one or both assigned VPN IPv4 addresses and save. The authenticated application starts interface-bound listeners; the private `data/vpn-access.json` persists the selected addresses. Refresh to see listener status and URLs; append `/mcp` to the dashboard address for MCP. No raw media port is exposed. A missing interface fails closed and the listener retries. Removing access or logging out can disconnect the current dashboard, so keep a local session/SSH available.
- **Camera routing:** pick an existing configured camera, choose Auto, Direct LAN, Tailscale, or ZeroTier, and save. This restarts only that camera's bridge when its route changes. Test the route to see the selected interface/UDP source and TCP signalling reachability. Actual fresh frames are still required to prove UDP media works.

### Keep local cameras reachable while accepting remote subnets

Tailscale's Linux policy table (normally table 52) can take precedence even when the camera's own LAN is reachable through the normal host route. For example, an advertised `192.168.0.0/24` can redirect a local nursery at `192.168.0.148` into Tailscale. Do not disable all subnet routes merely to fix this.

The optional `camera-routing` container starts with either managed VPN profile. For existing native clients, start it without duplicate VPN agents:

```sh
docker compose --profile camera-routing up -d --build momcozy camera-routing
```

In the dashboard's Camera routing section, use **Direct LAN** for a local camera, **Auto** for normal OS routing, or select the particular remote VPN. Direct LAN uses the best non-overlay route in the main routing table (including the VM's ordinary gateway). Tailscale uses its existing specific subnet route in table 52; ZeroTier uses its existing specific managed route in the main table. The selector does not invent missing remote routes, use an exit node, or translate overlapping camera addresses. An explicitly selected network with no matching path remains unreachable while the policy manager runs; select Auto to clear the preference. Multiple cameras must still have distinct private IPv4 addresses.

The nonroot app persists preferences to private `data/camera-routes.json`. A narrow Unix socket delivers only exact configured camera destinations to the dedicated NET_ADMIN routing container. It installs host-specific /32 policies using reserved priority 5190, routing table 42701 and protocol 242, leaves existing VPN and main routes intact, and checks for conflicting host policy. On shutdown or after the app stops renewing the configuration, it removes its own policies; the usual host routes then apply. Run it only in the dedicated VM/network namespace. A missing or stopped manager is reported in the dashboard. Do not rely on explicit preferences unless the route manager is running.

For short-term troubleshooting on the managed Linux namespace, an exact rule such as this can bypass Tailscale for the affected camera when the **main table** already has a correct LAN route:

```sh
docker compose exec -T tailscale ip -4 rule add pref 5200 to 192.168.0.148/32 lookup main
docker compose exec -T momcozy python /app/docker_service.py --check-routes
```

After saving Direct LAN in the dashboard and verifying it, remove only that temporary rule if you added it:

```sh
docker compose exec -T tailscale ip -4 rule del pref 5200 to 192.168.0.148/32 lookup main
```

The app's own priority is 5190, separate from this temporary diagnostic. Confirm fresh live video after routing changes.

For dashboard-controlled access keep `MOMCOZY_BIND=127.0.0.1`. If you previously configured `MOMCOZY_VPN_IPS` and the legacy relay, stop that relay and remove the variable from your private `.env` (preserve all other settings), then recreate the app. The panel will not override legacy settings. Existing native agents remain read-only in the panel; manage native enrollment and route policy on the host. The CLI alternatives below still work.

## 1. Choose the host

The recommended installation is a dedicated Debian or Ubuntu Linux VM on Proxmox (amd64) or a bridged Linux VM on Apple Silicon (arm64). The current direct BM04 implementation needs the OS's real routing table: it opens TCP 6668, discovers the route-selected local UDP source, advertises that IP and an ephemeral port to the camera, and establishes ICE/KCP media over UDP.

**Existing native VPN clients:** if Tailscale or ZeroTier already run inside that Linux VM, simply use them and skip the corresponding Docker VPN profile. The Momcozy container uses host networking and inherits the VM's routes. Do not run duplicate agents. Native clients are generally preferable for a shared machine.

**Docker-managed clients:** optional Compose profiles join the same Linux host network namespace. They need /dev/net/tun, NET_ADMIN and NET_RAW to manage kernel interfaces and routes. This is intentionally off by default and not suitable for an untrusted/shared host. The containers can modify the VM's routing/firewall. Run them in a dedicated VM, not directly on your Proxmox hypervisor. The app and dashboard relay remain unprivileged. No privileged mode or Docker socket mount. Persistent named volumes hold VPN identities; do not delete them unless you intend to re-enroll. Keep the volumes private.

macOS Docker Desktop host networking is not a real Linux host network namespace; VPN interface binding and UDP candidate advertisement are not guaranteed. Use a Linux VM for this configuration on your M1. A native macOS Tailscale Serve or SSH tunnel can be used for dashboard access when the existing loopback service is accessible, but camera routing must independently pass the tests below.

## 2. Join either overlay

From the repository checkout on your Linux Docker host:

```sh
cd ~/momcozy-docker
git pull --ff-only origin main
docker compose up -d --build momcozy
```

### Tailscale

If Tailscale is already installed directly in the VM, enable approved subnet routes with:

```sh
sudo tailscale set --accept-routes=true
tailscale ip -4
```

Otherwise use the optional Docker-managed client:

```sh
docker compose --profile tailscale up -d tailscale
docker compose --profile tailscale exec tailscale tailscale up --hostname=momcozy-mcp --accept-routes --accept-dns=false
docker compose --profile tailscale exec tailscale tailscale ip -4
```

Open the authentication URL provided by the CLI, approve the device if required, and allow the necessary connections in tailnet policy. No auth key is stored in Git or passed as an environment variable. The client persists across restarts. If the daemon is still starting, retry the `exec` command after a few seconds.

On every remote site, advertise the camera subnet from its existing subnet router and approve that route in the Tailscale admin console. The Momcozy host accepts the approved routes; it does not advertise its own LAN or become an exit node.

### ZeroTier

If ZeroTier is already running inside the VM, join your private network and authorize the node in your controller. Otherwise:

```sh
docker compose --profile zerotier up -d --build zerotier
docker compose --profile zerotier exec zerotier zerotier-cli join YOUR_NETWORK_ID
docker compose --profile zerotier exec zerotier zerotier-cli listnetworks
```

Authorize the node in your ZeroTier controller (Central or self-hosted). The node should show status OK and an assigned address. The Docker image is built using ZeroTier's signed Debian packages. The identity and joined networks persist in the Docker volume.

Add managed routes in your controller for each remote camera subnet, via the respective remote subnet router's ZeroTier address. Keep default-route and global-route acceptance disabled. Do not publish the raw camera ports.

## 3. Add the remote cameras

Add each camera to your existing private `config/cameras.json` using its actual routed RFC1918 LAN address and its **own** credential file. For example, a remote camera on 192.168.70.0/24:

```json
{
  "id": "remote-nursery",
  "ip": "192.168.70.25",
  "credentials": "remote-nursery.json",
  "codec": "hevc",
  "detection_interval": 5
}
```

Append the entry to the existing cameras array, not as a replacement. The OS selects the path per destination by default; the dashboard's optional per-camera route preference can override an overlapping route. No special protocol, port, or model field is necessary. Cameras at different locations need distinct addresses in non-overlapping subnets. Do not advertise the same destination via both networks unless you deliberately manage routing priority/failover; a VPN route can override a directly connected LAN route. Overlapping subnets are not automatically translated by this project.

**Important: TCP reachability is not enough.** The camera must also be able to reach the address and ephemeral UDP port advertised by the host (often its Tailscale or ZeroTier IPv4). Some subnet-router NAT setups allow outgoing TCP but do not permit unsolicited reverse UDP to that address. Prefer bidirectional routing with a correct return route on the camera's LAN gateway via the subnet router. On Tailscale, a Linux subnet router can disable subnet-route SNAT if required, but that requires appropriate return routes and firewall rules; do not blindly change a working network. With ZeroTier, use properly routed networks rather than relying on MASQUERADE alone if the return path fails. Limit firewall and overlay policy to the host and specific camera addresses, TCP 6668 and negotiated bidirectional UDP; do not expose ports to the internet.

After configuring or migrating a camera:

```sh
docker compose up -d --build momcozy
docker compose exec -T momcozy python /app/docker_service.py --check-routes
```

A single destination can also be checked before adding credentials:

```sh
docker compose exec -T momcozy python /app/vpn_access.py check 192.168.70.25 --expect tailscale
# For a ZeroTier route, use --expect zerotier instead.
```

The diagnostic reports the selected UDP source IP/interface, TCP 6668 reachability and whether the TCP source matches. It never logs in or sends camera footage; `udp_media_verified` stays false because TCP checks cannot prove ICE/media. If the source interface is wrong, inspect the VM's actual route (`ip route get 192.168.70.25`) and remote routes/policy. A camera is working only once its authenticated dashboard/MCP status shows fresh video/keyframes and you confirm playback/decoding. Direct LAN media has been tested on the BM04; cross-site UDP media needs a real test, especially over a relayed overlay connection, at each site.

## 4. Enable the remote dashboard and MCP with the legacy CLI relay (alternative)

If you used the dashboard configuration above, skip this section unless you want private HTTPS via Tailscale Serve.

Keep the main application listener local. For direct access via IPv4 on either overlay, use the optional VPN-only relay. It forwards only the authenticated web/API port, preserves Host, Origin and bearer headers, and binds to the specified address **and** its actual Linux VPN interface. Invalid/missing interface addresses fail closed, retrying independently of the camera service. No wildcard binding, public ports, or extra capabilities are granted to the relay.

In your existing private `.env`, set (replace the example addresses with the addresses assigned to the **Momcozy VM**, not camera addresses or site-router addresses):

```dotenv
MOMCOZY_BIND=127.0.0.1
MOMCOZY_VPN_IPS=100.90.10.20,10.147.17.42
```

Specify only the one you use, or a comma-separated list for both. Use only private IPv4 or Tailscale CGNAT IPv4; direct relay requires a primary IPv4 on `tailscale0` or a standard `zt...` interface. Entries are added individually to the exact Host allowlist. Set any additional approved hostname explicitly in `MOMCOZY_ALLOWED_HOSTS` including its port if applicable. Do not use wildcards. Use a current Linux kernel (5.7+) supporting unprivileged SO_BINDTODEVICE; older kernels that deny it leave the relay offline.

```sh
docker compose --profile vpn-dashboard up -d --build
docker compose --profile vpn-dashboard logs vpn-dashboard
```

From a trusted joined peer, open:
- Tailscale: `http://100.90.10.20:8080/`
- ZeroTier: `http://10.147.17.42:8080/`

For Hermes or another MCP client, append `/mcp` and send the normal `Authorization: Bearer ...` header. Use your configured port if different. Unlock the dashboard with the existing `config/api-token`. HTTP here travels within the encrypted private overlay; it does not provide browser HTTPS or end-to-end application TLS outside the overlay. Restrict access to approved users/devices in the Tailscale ACLs or ZeroTier flow rules. Never publish the service to the public internet. If any HTTP client insists on HTTPS, use private Tailscale Serve or a trusted private TLS reverse proxy instead.

### Optional private HTTPS on Tailscale

On a managed Tailscale node, after enabling MagicDNS and HTTPS certificates in your tailnet:

```sh
docker compose --profile tailscale exec tailscale tailscale serve status
docker compose --profile tailscale exec tailscale tailscale serve --bg --https=443 http://127.0.0.1:8080
```

On a native node use the corresponding local `tailscale serve` commands (with sudo if required). Check existing Serve rules before using this on a shared node; do not replace another service's route. Add the exact returned host (for example `momcozy-mcp.example.ts.net`, no scheme or path) to `MOMCOZY_ALLOWED_HOSTS` in your existing .env, preserving any current values, then recreate the app. Use `https://momcozy-mcp.example.ts.net/` or `/mcp`. Serve is tailnet-only; **never use Funnel**. The bearer token is still required. The direct relay profile is not needed if you only use Serve.

## Lifecycle

Explicit profiles are opt-in and existing normal Docker commands work without VPNs. You can persist enabled profiles in the private .env (for example `COMPOSE_PROFILES=tailscale,zerotier,vpn-dashboard` for all three Docker-managed services). Do not enable a managed VPN profile if using its native agent.

For dashboard-managed access, uncheck the selected addresses and save. To stop only **legacy relay** access:

```sh
docker compose --profile vpn-dashboard stop vpn-dashboard
```

To remove explicit camera routing preferences, select Auto for each camera. To stop the routing service and return to normal host routing, stop `camera-routing`. To stop a managed VPN client (remote cameras on its routes will disconnect):

```sh
docker compose --profile tailscale stop tailscale
docker compose --profile zerotier stop zerotier
```

Do not use `docker compose down -v` unless you want to remove the VPN registrations. Existing VPN node state remains in named volumes. After upgrading or re-enabling, check route selection and confirm fresh camera frames.

References: [Tailscale subnet routers](https://tailscale.com/docs/features/subnet-routers), [Tailscale Serve](https://tailscale.com/docs/features/tailscale-serve), [ZeroTier physical routing](https://docs.zerotier.com/route-between-phys-and-virt/), [ZeroTier Docker](https://docs.zerotier.com/docker/).
