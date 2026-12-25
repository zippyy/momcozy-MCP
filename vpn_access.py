"""VPN-only authenticated API relay and uncredentialed routed-camera diagnostics.

Kernel routes belong to the host. Never proxy the unauthenticated media ports.
"""
from __future__ import annotations

import argparse
import asyncio
import ipaddress
import json
import logging
import os
import socket
import struct
import sys

LOG = logging.getLogger("momcozy.vpn")
PRIVATE = tuple(ipaddress.ip_network(value) for value in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
TAILNET = ipaddress.ip_network("100.64.0.0/10")


def vpn_ips(value):
    values = [v.strip() for v in value.split(",") if v.strip()]
    if len(values) > 8:
        raise ValueError("At most eight VPN IPv4 addresses")
    result = []
    for v in values:
        addr = ipaddress.IPv4Address(v)
        if not (addr in TAILNET or any(addr in n for n in PRIVATE)):
            raise ValueError("Specify private or Tailscale CGNAT IPv4 addresses")
        if str(addr) not in result:
            result.append(str(addr))
    return result


def api_port(value):
    port = int(value)
    if not 1024 <= port <= 65535 or 8765 <= port <= 8772:
        raise ValueError("Invalid API port")
    return port


def vpn_hosts(value, port):
    return [host for ip in vpn_ips(value) for host in (ip, f"{ip}:{port}")]


def iface_kind(name):
    if name == "tailscale0":
        return "tailscale"
    if name and name.startswith("zt") and len(name) > 2:
        return "zerotier"
    return "other" if name else "unknown"


def address_interfaces():
    """Linux kernel IPv4 addresses. Never infer an interface from IP range."""
    if not sys.platform.startswith("linux"):
        return {}
    import fcntl
    result = {}
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        for _, name in socket.if_nameindex():
            try:
                data = fcntl.ioctl(sock.fileno(), 0x8915, struct.pack("256s", name.encode()[:15]))
                addr = socket.inet_ntoa(data[20:24])
                result.setdefault(addr, []).append(name)
            except OSError:
                continue
    return result


def overlay_interface(ip):
    matches = address_interfaces().get(ip, [])
    if len(matches) == 1 and iface_kind(matches[0]) in ("tailscale", "zerotier"):
        return matches[0]
    raise OSError("IP is not uniquely assigned to a supported VPN interface")


def route_check(ip, timeout=3):
    """Route-selected UDP source and TCP handshake only; no camera data or auth."""
    addr = ipaddress.IPv4Address(ip)
    if not any(addr in n for n in PRIVATE):
        raise ValueError("Camera must use its routed private IPv4 address")
    result = {"destination": str(addr), "source": None, "interface": None,
              "network": "unknown", "tcp_6668": False, "udp_media_verified": False}
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
            udp.connect((str(addr), 6668))  # route lookup only, sends no payload
            source = udp.getsockname()[0]
        result["source"] = source
        matches = address_interfaces().get(source, [])
        if len(matches) == 1:
            result["interface"] = matches[0]
            result["network"] = iface_kind(matches[0])
    except OSError:
        return result
    try:
        with socket.create_connection((str(addr), 6668), timeout=timeout) as tcp:
            result["tcp_6668"] = True
            result["tcp_source_matches_udp"] = tcp.getsockname()[0] == source
    except OSError:
        pass
    return result


def overlay_listener(ip, port):
    """A listener on exactly one real VPN interface, not a wildcard or LAN IP."""
    interface = overlay_interface(ip)
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        # Linux >= 5.7 supports setting this on an initially unbound socket
        # without CAP_NET_RAW. Fail closed on kernels that reject it.
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, interface.encode() + b"\0")
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((ip, port))
        sock.listen(32)
        sock.setblocking(False)
        return sock
    except Exception:
        sock.close()
        raise


async def pump(reader, writer):
    while True:
        chunk = await asyncio.wait_for(reader.read(65536), 180)
        if not chunk:
            if writer.can_write_eof():
                writer.write_eof()
            return
        writer.write(chunk)
        await asyncio.wait_for(writer.drain(), 30)


class Relay:
    def __init__(self, port, limit=32):
        self.port, self.limit, self.active = port, limit, 0
        self.clients = set()

    def close_clients(self):
        for writer in list(self.clients):
            writer.close()

    async def handle(self, reader, writer):
        if self.active >= self.limit:
            writer.close()
            return
        self.active += 1
        self.clients.add(writer)
        upstream = None
        tasks = []
        try:
            other, upstream = await asyncio.wait_for(
                asyncio.open_connection("127.0.0.1", self.port), 5)
            tasks = [asyncio.create_task(pump(reader, upstream)),
                     asyncio.create_task(pump(other, writer))]
            await asyncio.gather(*tasks)
        except (OSError, asyncio.TimeoutError):
            pass
        finally:
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            for stream in (upstream, writer):
                if stream:
                    stream.close()
            self.clients.discard(writer)
            self.active -= 1


async def serve_ip(ip, port, relay, changed=lambda active: None):
    while True:
        server = None
        try:
            sock = overlay_listener(ip, port)
            server = await asyncio.start_server(relay.handle, sock=sock)
            changed(True)
            LOG.info("VPN-only API listener active at %s:%d", ip, port)
            iface = overlay_interface(ip)
            while True:
                await asyncio.sleep(5)
                if overlay_interface(ip) != iface:
                    raise OSError("VPN interface changed")
        except OSError:
            LOG.warning("VPN listener not available at %s; retrying", ip)
        finally:
            changed(False)
            relay.close_clients()
            if server:
                server.close()
                await server.wait_closed()
        await asyncio.sleep(5)


async def serve(ips, port):
    await asyncio.gather(*(serve_ip(ip, port, Relay(port)) for ip in ips))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("serve")
    check = sub.add_parser("check")
    check.add_argument("camera_ip")
    check.add_argument("--expect", choices=("tailscale", "zerotier", "other"))
    args = parser.parse_args()
    if args.action == "check":
        result = route_check(args.camera_ip)
        print(json.dumps(result, indent=2))
        return 0 if result["tcp_6668"] and result.get("tcp_source_matches_udp") and (
            not args.expect or result["network"] == args.expect) else 1
    ips = vpn_ips(os.environ.get("MOMCOZY_VPN_IPS", ""))
    if not ips:
        raise SystemExit("Set MOMCOZY_VPN_IPS to explicit assigned VPN IPv4 addresses")
    port = api_port(os.environ.get("MOMCOZY_PORT", "8080"))
    asyncio.run(serve(ips, port))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    raise SystemExit(main())
