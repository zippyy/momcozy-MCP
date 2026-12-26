"""Reconcile only per-camera IPv4 policy routes in a dedicated Linux table.

Never add a default route, change VPN membership, or edit other routing tables.
"""
import ipaddress
import json
import os
import re
import signal
import socketserver
import stat
import subprocess
import time

SOCKET = "/control/routes.sock"
TABLE = 42701
PREF = 5190  # Before Tailscale's 52xx rules; local table (priority 0) stays first.
PROTO = 242
MODES = {"lan", "tailscale", "zerotier"}
PRIVATE = tuple(ipaddress.ip_network(x) for x in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
IFNAME = re.compile(r"[a-zA-Z0-9_.:-]{1,15}\Z")


def run(*args, missing_ok=False):
    result = subprocess.run(["ip", *map(str, args)], capture_output=True, text=True, timeout=3)
    if result.returncode:
        if missing_ok and "FIB table does not exist" in result.stderr:
            return "[]"
        raise RuntimeError("Kernel route operation failed")
    return result.stdout


def read_routes(table):
    return json.loads(run("-j", "-4", "route", "show", "table", table, missing_ok=True))


def validate(request):
    if not isinstance(request, dict) or set(request) != {"routes"}:
        raise ValueError()
    entries = request["routes"]
    if not isinstance(entries, dict) or len(entries) > 8:
        raise ValueError()
    out = {}
    for ip, mode in entries.items():
        addr = ipaddress.IPv4Address(ip)
        if not any(addr in net for net in PRIVATE) or mode not in ("lan", "tailscale", "zerotier"):
            raise ValueError()
        out[str(addr)] = mode
    return out


def interface_mode(dev):
    if not isinstance(dev, str) or not IFNAME.fullmatch(dev):
        return None
    if dev == "tailscale0":
        return "tailscale"
    if dev.startswith("zt"):
        return "zerotier"
    if dev == "lo" or dev == "docker0" or dev.startswith(("veth", "br-")):
        return None
    return "lan"


def select_route(ip, mode, routes):
    """Select best existing path in requested network, never synthesize a gateway."""
    address = ipaddress.IPv4Address(ip)
    matches = []
    for r in routes:
        try:
            if r.get("type", "unicast") != "unicast" or r.get("nexthops"):
                continue
            dst = r.get("dst", "default")
            subnet = ipaddress.IPv4Network("0.0.0.0/0" if dst == "default" else dst, strict=False)
            if address not in subnet or interface_mode(r.get("dev")) != mode:
                continue
            if mode != "lan" and subnet.prefixlen == 0:
                continue
            if "linkdown" in r.get("flags", []):
                continue
            gateway = str(ipaddress.IPv4Address(r["gateway"])) if r.get("gateway") else None
            source = str(ipaddress.IPv4Address(r["prefsrc"])) if r.get("prefsrc") else None
            matches.append((-subnet.prefixlen, int(r.get("metric", 0)),
                            (r["dev"], gateway, source)))
        except (ValueError, TypeError, KeyError):
            continue
    if not matches:
        return None
    best = min((x[0], x[1]) for x in matches)
    paths = {x[2] for x in matches if x[:2] == best}
    return next(iter(paths)) if len(paths) == 1 else None


def owned_route(r):
    return str(r.get("protocol")) == str(PROTO)


def owned_rule(r):
    return (r.get("priority") == PREF and str(r.get("table")) == str(TABLE)
            and str(r.get("protocol")) == str(PROTO))


def route_rules():
    return json.loads(run("-details", "-j", "-4", "rule", "show"))


def destination(value):
    net = ipaddress.IPv4Network(value)
    if net.prefixlen != 32 or not any(net.network_address in n for n in PRIVATE):
        raise RuntimeError("Non-camera route in reserved table")
    return str(net.network_address)


class Manager:
    def reconcile(self, desired):
        rules = route_rules()
        existing = read_routes(TABLE)
        # Do not commandeer an occupied policy table or rule priority.
        if any(not owned_route(r) for r in existing) or any(
            (r.get("priority") == PREF or str(r.get("table")) == str(TABLE)) and not owned_rule(r)
            for r in rules
        ):
            raise RuntimeError("Camera routing reservation conflicts with host policy")
        old_rules = {destination(r["dst"]) for r in rules if owned_rule(r)}
        old_routes = {destination(r["dst"]): r for r in existing}
        main = read_routes("main") if desired else []
        ts = read_routes(52) if "tailscale" in desired.values() else []
        result = {}
        # Remove obsolete rules first, then their routes. Only ours are touched.
        for ip in sorted(old_rules - desired.keys()):
            run("-4", "rule", "del", "pref", PREF, "to", ip+"/32", "lookup", TABLE, "protocol", PROTO)
        for ip in sorted(old_routes.keys() - desired.keys()):
            run("-4", "route", "del", *([old_routes[ip]["type"]] if old_routes[ip].get("type") == "unreachable" else []), ip+"/32", "table", TABLE, "proto", PROTO)
        for ip, mode in sorted(desired.items()):
            path = select_route(ip, mode, ts if mode == "tailscale" else main)
            old = old_routes.get(ip, {})
            # An unavailable explicit preference must not fall through to a
            # different site with an overlapping address.
            if path is None:
                if old.get("type") != "unreachable":
                    run("-4", "route", "replace", "unreachable", ip+"/32", "table", TABLE, "proto", PROTO)
            else:
                dev, gateway, source = path
                if (old.get("type", "unicast") != "unicast" or
                    (old.get("dev"), old.get("gateway"), old.get("prefsrc")) != path):
                    args = ["-4", "route", "replace", ip+"/32", "table", TABLE, "proto", PROTO]
                    if gateway:
                        args += ["via", gateway, "dev", dev, "onlink"]
                    else:
                        args += ["dev", dev]
                    if source:
                        args += ["src", source]
                    run(*args)
            if ip not in old_rules:
                run("-4", "rule", "add", "pref", PREF, "to", ip+"/32", "lookup", TABLE, "protocol", PROTO)
            result[ip] = {"mode": mode, "state": "applied" if path else "unavailable",
                          "interface": path[0] if path else None,
                          "gateway": path[1] if path else None}
        return result


def main():
    manager = Manager()
    stop = False
    last_request = time.monotonic()
    desired = {}
    def shutdown(*_):
        nonlocal stop
        stop = True
    os.makedirs(os.path.dirname(SOCKET), exist_ok=True)
    os.chmod(os.path.dirname(SOCKET), 0o755)
    if os.path.lexists(SOCKET):
        if not stat.S_ISSOCK(os.lstat(SOCKET).st_mode):
            raise RuntimeError("Invalid control socket")
        os.unlink(SOCKET)
    # Clean up any rules left by an ungraceful previous exit.
    manager.reconcile({})
    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            nonlocal last_request, desired
            self.request.settimeout(3)
            try:
                line = self.rfile.readline(2049)
                if len(line) > 2048 or not line.endswith(b"\n"):
                    raise ValueError()
                requested = validate(json.loads(line))
                result = manager.reconcile(requested)
                desired = requested
                last_request = time.monotonic()
                response = {"ok": True, "result": result}
            except (ValueError, TypeError):
                response = {"ok": False, "error": "Invalid camera route request"}
            except Exception:
                # Repair a partially applied request without modifying foreign routes.
                try:
                    manager.reconcile(desired)
                except Exception:
                    pass
                response = {"ok": False, "error": "Camera route policy unavailable"}
            try:
                self.wfile.write(json.dumps(response).encode()+b"\n")
            except OSError:
                pass
    try:
        with socketserver.UnixStreamServer(SOCKET, Handler) as server:
            os.chmod(SOCKET, 0o666)
            server.timeout = 1
            for sig in (signal.SIGINT, signal.SIGTERM):
                signal.signal(sig, shutdown)
            while not stop:
                server.handle_request()
                # Remove stale policies if the controlling camera app stops.
                if desired and time.monotonic() - last_request > 45:
                    manager.reconcile({})
                    desired = {}
    finally:
        try:
            manager.reconcile({})
        finally:
            if os.path.lexists(SOCKET):
                os.unlink(SOCKET)


if __name__ == "__main__":
    main()
