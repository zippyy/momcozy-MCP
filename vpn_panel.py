"""Authenticated dashboard VPN settings, without Docker socket or host privileges."""
import asyncio
import hmac
import json
import logging
from pathlib import Path
import secrets
import socket
import os
import tempfile

from vpn_access import address_interfaces, iface_kind, vpn_ips, overlay_interface, Relay, serve_ip

LOG = logging.getLogger("momcozy.vpn")
PROVIDERS = ("tailscale", "zerotier")


def overlay_addresses():
    output = {}
    try:
        interfaces_by_ip = address_interfaces()
    except OSError:
        return output
    for ip, interfaces in interfaces_by_ip.items():
        if len(interfaces) != 1 or iface_kind(interfaces[0]) not in PROVIDERS:
            continue
        try:
            vpn_ips(ip)
        except ValueError:
            continue
        output[ip] = iface_kind(interfaces[0])
    return output


def agent_request(provider, request):
    if provider not in PROVIDERS:
        raise ValueError("Unknown provider")
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(40)
            sock.connect(f"/run/momcozy-{provider}/vpn.sock")
            sock.sendall(json.dumps(request).encode() + b"\n")
            with sock.makefile("rb") as stream:
                data = json.loads(stream.readline(131073))
        if not isinstance(data, dict) or not data.get("ok"):
            raise RuntimeError("VPN client unavailable or command rejected")
        return data["result"]
    except (OSError, ValueError, KeyError):
        raise RuntimeError("Managed VPN client unavailable; start its Compose profile") from None


def private_write(path, value):
    path = Path(path)
    fd, name = tempfile.mkstemp(prefix=".vpn-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(value)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def route_request(routes):
    """Send only a bounded map of configured IPv4 camera destinations."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(12)
            sock.connect("/run/momcozy-routing/routes.sock")
            sock.sendall(json.dumps({"routes": routes}).encode() + b"\n")
            with sock.makefile("rb") as stream:
                data = json.loads(stream.readline(16385))
        if not isinstance(data, dict) or data.get("ok") is not True or not isinstance(data.get("result"), dict):
            raise RuntimeError("Camera route policy rejected")
        return data["result"]
    except (OSError, ValueError, KeyError):
        raise RuntimeError("Camera routing service unavailable") from None


class CameraRoutes:
    MODES = ("auto", "lan", "tailscale", "zerotier")

    def __init__(self, data, cameras):
        self.path = Path(data) / "camera-routes.json"
        self.cameras = cameras
        self.desired = {}
        self.results = {}
        self.available = False
        self.lock = asyncio.Lock()
        self.task = None
        if self.path.exists():
            try:
                raw = json.loads(self.path.read_text())
                if not isinstance(raw, dict):
                    raise ValueError()
                for cid, entry in raw.items():
                    if cid in cameras and isinstance(entry, dict) and entry.get("ip") == cameras[cid].cfg.ip and entry.get("mode") in self.MODES[1:]:
                        self.desired[cid] = entry["mode"]
            except (OSError, ValueError):
                LOG.warning("Invalid camera route preferences; using automatic routing")

    def payload(self, desired):
        return {self.cameras[cid].cfg.ip: mode for cid, mode in desired.items()}

    async def apply(self, desired):
        result = await asyncio.to_thread(route_request, self.payload(desired))
        next_results = {cid: result.get(self.cameras[cid].cfg.ip, {}) for cid in desired}
        if any(r.get("mode") != desired[cid] for cid, r in next_results.items()):
            raise RuntimeError("Incomplete camera route result")
        return next_results

    def publish(self, desired, results):
        was_available = self.available
        old = self.results
        old_desired = self.desired
        self.results = results
        self.desired = desired
        self.available = True
        for cid in set(old_desired) | set(desired):
            if not was_available or old.get(cid) != results.get(cid) or old_desired.get(cid) != desired.get(cid):
                self.cameras[cid].request_restart()

    async def loop(self):
        while True:
            async with self.lock:
                try:
                    self.publish(self.desired, await self.apply(self.desired))
                except (RuntimeError, OSError):
                    self.available = False
            await asyncio.sleep(5)

    async def save(self, cid, mode):
        if not isinstance(cid, str) or cid not in self.cameras or mode not in self.MODES:
            raise ValueError("Invalid camera routing preference")
        async with self.lock:
            desired = dict(self.desired)
            if mode == "auto":
                desired.pop(cid, None)
            else:
                desired[cid] = mode
            results = await self.apply(desired)
            try:
                private_write(self.path, json.dumps({cid: {"ip": self.cameras[cid].cfg.ip, "mode": value}
                                                     for cid, value in desired.items()}) + "\n")
            except OSError:
                # Revert the kernel policy if persisting the new choice fails.
                await self.apply(self.desired)
                raise
            self.publish(desired, results)

    def info(self):
        return {"available": self.available, "cameras": {
            cid: {"mode": self.desired.get(cid, "auto"),
                  "state": (self.results.get(cid, {}).get("state", "pending") if self.available else "manager unavailable")
                           if cid in self.desired else "automatic",
                  "interface": self.results.get(cid, {}).get("interface") if self.available else None}
            for cid in self.cameras}}


class VPNPanel:
    def __init__(self, data, port, bind="127.0.0.1", legacy="", cameras=None):
        self.data = Path(data)
        self.camera_routes = CameraRoutes(data, cameras if cameras is not None else {})
        self.port = port
        self.legacy = vpn_ips(legacy)
        self.editable = bind == "127.0.0.1" and not self.legacy
        self.path = self.data / "vpn-access.json"
        self.token_path = self.data / "vpn-admin-token"
        self.desired = []
        self.active = set()
        self.tasks = {}
        self.relays = {}
        self.update_hosts = lambda ips: None
        self.lock = asyncio.Lock()
        self.agent_locks = {p: asyncio.Lock() for p in PROVIDERS}
        self.admin_token = None
        try:
            if not self.token_path.exists() and not self.token_path.is_symlink():
                private_write(self.token_path, secrets.token_hex(32) + "\n")
            if not self.token_path.is_symlink() and self.token_path.is_file() and not self.token_path.stat().st_mode & 0o077:
                token = self.token_path.read_bytes().strip()
                if len(token) == 64 and all(c in b"0123456789abcdef" for c in token):
                    self.admin_token = token
        except OSError:
            LOG.warning("VPN admin token unavailable; network changes disabled")
        if self.editable and self.path.exists():
            try:
                raw = json.loads(self.path.read_text())
                if not isinstance(raw, list) or any(not isinstance(i, str) for i in raw):
                    raise ValueError()
                self.desired = vpn_ips(",".join(raw))
            except (OSError, ValueError):
                LOG.warning("Invalid saved VPN access; no dashboard listeners started")

    def admin(self, scope):
        headers = [v for k, v in scope["headers"] if k.lower() == b"x-momcozy-vpn-admin"]
        return bool(self.admin_token and len(headers) == 1 and hmac.compare_digest(self.admin_token, headers[0]))

    def reconcile(self):
        self.update_hosts(self.desired)
        for ip in list(self.tasks):
            if ip not in self.desired:
                self.tasks.pop(ip).cancel()
                self.relays.pop(ip).close_clients()
                self.active.discard(ip)
        for ip in self.desired:
            if ip not in self.tasks:
                relay = Relay(self.port)
                self.relays[ip] = relay
                def changed(active, address=ip):
                    if active and address in self.desired:
                        self.active.add(address)
                    else:
                        self.active.discard(address)
                self.tasks[ip] = asyncio.create_task(serve_ip(ip, self.port, relay, changed))

    def start(self):
        self.reconcile()
        self.camera_routes.task = asyncio.create_task(self.camera_routes.loop())

    async def stop(self):
        tasks = list(self.tasks.values())
        if self.camera_routes.task:
            tasks.append(self.camera_routes.task)
        for task in tasks:
            task.cancel()
        for relay in self.relays.values():
            relay.close_clients()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.tasks.clear()
        self.relays.clear()
        self.active.clear()

    async def save(self, addresses):
        if not self.editable:
            raise ValueError("Use loopback binding and remove legacy MOMCOZY_VPN_IPS before editing access")
        if not isinstance(addresses, list) or any(not isinstance(i, str) for i in addresses):
            raise ValueError("Select VPN addresses")
        if len(addresses) > 8 or any("," in i or not i.strip() or i != i.strip() for i in addresses):
            raise ValueError("Invalid VPN addresses")
        desired = vpn_ips(",".join(addresses))
        async with self.lock:
            for address in set(desired) - set(self.desired):
                try:
                    overlay_interface(address)
                except OSError:
                    raise ValueError("Select only currently assigned VPN addresses") from None
            private_write(self.path, json.dumps(desired) + "\n")
            self.desired = desired
            self.reconcile()

    async def request(self, provider, request):
        if provider not in PROVIDERS:
            raise ValueError("Unknown VPN provider")
        async with self.agent_locks[provider]:
            return await asyncio.to_thread(agent_request, provider, request)

    async def status(self, admin=False):
        addresses = overlay_addresses()
        async def provider_status(provider):
            try:
                return await self.request(provider, {"action": "status", "admin": bool(admin)})
            except RuntimeError:
                return {"managed": False, "state": "Native / detected" if provider in addresses.values() else "Not started"}
        results = await asyncio.gather(*(provider_status(p) for p in PROVIDERS))
        return {"admin": bool(admin), "admin_available": bool(self.admin_token),
                "providers": dict(zip(PROVIDERS, results)),
                "addresses": [{"ip": ip, "provider": p} for ip, p in sorted(addresses.items())],
                "selected": self.legacy if self.legacy else self.desired,
                "active": sorted(self.active), "legacy": bool(self.legacy),
                "editable": self.editable, "port": self.port, "camera_routes": self.camera_routes.info()}
