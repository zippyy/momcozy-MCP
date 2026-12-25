"""Narrow Unix-socket control plane for the optional Docker VPN nodes."""
import json
import os
import re
import signal
import socketserver
import stat
import subprocess
import sys
from urllib.parse import urlsplit

SOCKET = "/control/vpn.sock"
NETWORK = re.compile(r"[0-9a-fA-F]{16}\Z")
TS = ["tailscale", "--socket=/var/run/tailscale/tailscaled.sock"]
ZT = ["zerotier-cli"]


def cli(args, timeout=12):
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)


def load(args):
    result = cli(args)
    return json.loads(result.stdout) if result.returncode == 0 else None


def auth_url(value):
    try:
        u = urlsplit(value)
        return value if u.scheme == "https" and u.netloc == "login.tailscale.com" and u.path.startswith("/") else None
    except (ValueError, TypeError, AttributeError):
        return None


def status(provider, admin):
    if provider == "tailscale":
        raw = load(TS + ["status", "--json"])
        if not isinstance(raw, dict):
            return {"managed": True, "state": "Starting"}
        prefs = (load(TS + ["debug", "prefs"]) or {}) if raw.get("BackendState") == "Running" else {}
        data = {"managed": True, "state": raw.get("BackendState", "Unknown"),
                "accept_routes": prefs.get("RouteAll") if isinstance(prefs, dict) else None}
        if admin:
            data["auth_url"] = auth_url(raw.get("AuthURL"))
        return data
    raw = load(ZT + ["-j", "info"])
    nets = load(ZT + ["-j", "listnetworks"])
    return {"managed": True, "state": "Online" if isinstance(raw, dict) and raw.get("online") else "Offline",
            "node_id": raw.get("address") if isinstance(raw, dict) else None,
            "networks": [
                {"id": n.get("nwid") or n.get("id"), "name": n.get("name"),
                 "state": n.get("status"), "addresses": n.get("assignedAddresses", []),
                 "accept_routes": n.get("allowManaged")}
                for n in nets if isinstance(n, dict) and NETWORK.fullmatch(str(n.get("nwid") or n.get("id")))
            ] if isinstance(nets, list) else []}


def dispatch(provider, request):
    if not isinstance(request, dict):
        raise ValueError()
    action = request.get("action")
    if action == "status" and set(request) == {"action", "admin"} and type(request["admin"]) is bool:
        return status(provider, request["admin"])
    if provider == "tailscale":
        if action == "connect" and set(request) == {"action"}:
            # The interactive URL is retrieved from status even if 'up' times out.
            result = cli(TS + ["up", "--hostname=momcozy-mcp", "--accept-routes=true",
                               "--accept-dns=false", "--timeout=5s"])
            data = status(provider, True)
            if not data.get("auth_url"):
                for url in re.findall(r"https://login\.tailscale\.com/[^\s]+", result.stdout + "\n" + result.stderr):
                    if auth_url(url):
                        data["auth_url"] = url
                        break
            if result.returncode and not data.get("auth_url") and data.get("state") != "Running":
                raise RuntimeError()
            return data
        if action == "routes" and set(request) == {"action", "enabled"} and type(request["enabled"]) is bool:
            args = TS + ["set", "--accept-routes=" + str(request["enabled"]).lower()]
        elif action == "disconnect" and set(request) == {"action"}:
            args = TS + ["logout"]
        else:
            raise ValueError()
    else:
        nid = request.get("network")
        if not isinstance(nid, str) or not NETWORK.fullmatch(nid):
            raise ValueError()
        nid = nid.lower()
        if action in ("join", "leave") and set(request) == {"action", "network"}:
            args = ZT + [action, nid]
        elif action == "routes" and set(request) == {"action", "network", "enabled"} and type(request["enabled"]) is bool:
            args = ZT + ["set", nid, "allowManaged=" + str(int(request["enabled"]))]
        else:
            raise ValueError()
    if cli(args).returncode:
        raise RuntimeError()
    if provider == "zerotier" and action == "join":
        # New private networks may install managed routes, never a default route,
        # global routes or DNS. Do not change settings on unrelated networks.
        for setting in ("allowDefault=0", "allowGlobal=0", "allowDNS=0", "allowManaged=1"):
            if cli(ZT + ["set", nid, setting]).returncode:
                raise RuntimeError()
    return status(provider, True)


def main(provider):
    if provider == "tailscale":
        os.makedirs("/var/run/tailscale", exist_ok=True)
        command = ["tailscaled", "--statedir=/var/lib/tailscale", "--tun=tailscale0",
                   "--socket=/var/run/tailscale/tailscaled.sock"]
    elif provider == "zerotier":
        command = ["/usr/sbin/zerotier-one", "/var/lib/zerotier-one"]
    else:
        raise SystemExit("Unknown provider")
    os.makedirs(os.path.dirname(SOCKET), mode=0o755, exist_ok=True)
    # Existing named volumes can predate the image permission fix. Only this
    # dedicated control volume is searchable by the nonroot app; never change
    # permissions on the VPN identity/state volumes.
    os.chmod(os.path.dirname(SOCKET), 0o755)
    if os.path.lexists(SOCKET):
        if not stat.S_ISSOCK(os.lstat(SOCKET).st_mode):
            raise SystemExit("Invalid control socket")
        os.unlink(SOCKET)
    stopping = False

    def stop(*_):
        nonlocal stopping
        stopping = True

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            self.request.settimeout(3)
            try:
                line = self.rfile.readline(2049)
                if not line.endswith(b"\n") or len(line) > 2048:
                    raise ValueError()
                result = dispatch(provider, json.loads(line))
                data = {"ok": True, "result": result}
            except ValueError:
                data = {"ok": False, "error": "Invalid VPN action"}
            except Exception:
                data = {"ok": False, "error": "VPN client unavailable or command rejected"}
            try:
                self.wfile.write(json.dumps(data).encode() + b"\n")
            except OSError:
                pass

    daemon = subprocess.Popen(command)
    try:
        with socketserver.UnixStreamServer(SOCKET, Handler) as server:
            # Dedicated volume shared only with the nonroot camera application.
            # It is not the daemon's native admin socket or state directory.
            os.chmod(SOCKET, 0o666)
            server.timeout = 0.5
            for sig in (signal.SIGINT, signal.SIGTERM):
                signal.signal(sig, stop)
            while not stopping and daemon.poll() is None:
                server.handle_request()
    finally:
        if os.path.lexists(SOCKET):
            os.unlink(SOCKET)
        if daemon.poll() is None:
            daemon.terminate()
            try:
                daemon.wait(timeout=8)
            except subprocess.TimeoutExpired:
                daemon.kill()
                daemon.wait()
    return 0 if stopping else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))
