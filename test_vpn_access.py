import asyncio
import socket
import unittest
from unittest.mock import MagicMock, patch

import vpn_access as v


class VPNTests(unittest.TestCase):
    def test_exact_private_hosts(self):
        self.assertEqual(v.vpn_hosts("100.91.10.5, 10.18.20.3", 8080),
                         ["100.91.10.5", "100.91.10.5:8080", "10.18.20.3", "10.18.20.3:8080"])
        self.assertEqual(v.vpn_hosts("", 8080), [])
        for val in ("0.0.0.0", "127.0.0.1", "8.8.8.8", "192.168.1.0/24", "::", "example.com"):
            with self.assertRaises(ValueError):
                v.vpn_ips(val)
        for port in (80, 8765, 70000):
            with self.assertRaises(ValueError):
                v.api_port(port)

    @patch("vpn_access.address_interfaces")
    def test_interface_verification(self, interfaces):
        interfaces.return_value = {"100.80.90.100": ["tailscale0"], "10.0.0.2": ["ztabc123"],
                                   "192.168.0.1": ["eth0"], "10.0.0.3": ["ztabc", "eth0"]}
        self.assertEqual(v.overlay_interface("100.80.90.100"), "tailscale0")
        self.assertEqual(v.overlay_interface("10.0.0.2"), "ztabc123")
        for ip in ("192.168.0.1", "10.0.0.3", "10.0.0.4"):
            with self.assertRaises(OSError):
                v.overlay_interface(ip)

    @patch("vpn_access.socket.socket")
    @patch("vpn_access.overlay_interface", return_value="tailscale0")
    def test_socket_is_bound_to_exact_interface_and_ip(self, interface, socket_factory):
        sock = socket_factory.return_value
        self.assertIs(v.overlay_listener("100.80.90.100", 8080), sock)
        sock.setsockopt.assert_any_call(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, b"tailscale0\0")
        sock.bind.assert_called_once_with(("100.80.90.100", 8080))
        sock.setsockopt.side_effect = OSError("not permitted")
        with self.assertRaises(OSError):
            v.overlay_listener("100.80.90.100", 8080)
        sock.close.assert_called_once()
        self.assertEqual(sock.bind.call_count, 1)

    @patch("vpn_access.address_interfaces", return_value={"100.80.90.100": ["tailscale0"]})
    @patch("vpn_access.socket.create_connection")
    @patch("vpn_access.socket.socket")
    def test_probe_does_not_send_data_or_claim_media_verified(self, socket_factory, connect, interfaces):
        udp = socket_factory.return_value.__enter__.return_value
        udp.getsockname.return_value = ("100.80.90.100", 1234)
        tcp = connect.return_value.__enter__.return_value
        tcp.getsockname.return_value = ("100.80.90.100", 1235)
        status = v.route_check("192.168.70.5")
        udp.connect.assert_called_with(("192.168.70.5", 6668))
        connect.assert_called_with(("192.168.70.5", 6668), timeout=3)
        udp.send.assert_not_called()
        tcp.send.assert_not_called()
        self.assertTrue(status["tcp_6668"])
        self.assertTrue(status["tcp_source_matches_udp"])
        self.assertFalse(status["udp_media_verified"])
        self.assertEqual(status["network"], "tailscale")
        with self.assertRaises(ValueError):
            v.route_check("1.1.1.1")


class RelayTests(unittest.IsolatedAsyncioTestCase):
    async def test_preserves_http_host_authorization_and_body(self):
        request = (b"POST /mcp HTTP/1.1\r\nHost: 100.90.1.2:8080\r\n"
                   b"Authorization: Bearer synthetic-token\r\nContent-Length: 2\r\n\r\n{}")
        seen = []
        async def backend(reader, writer):
            seen.append(await reader.readexactly(len(request)))
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")
            await writer.drain()
            writer.close()
        target = await asyncio.start_server(backend, "127.0.0.1", 0)
        relay = v.Relay(target.sockets[0].getsockname()[1])
        # Exercise bytes relay on loopback; production overlay_listener checks the real interface.
        front = await asyncio.start_server(relay.handle, "127.0.0.1", 0)
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", front.sockets[0].getsockname()[1])
            writer.write(request)
            await writer.drain()
            writer.write_eof()
            response = await asyncio.wait_for(reader.read(), 3)
            self.assertIn(b"200 OK", response)
            self.assertEqual(seen, [request])
            writer.close()
            await writer.wait_closed()
        finally:
            front.close()
            target.close()
            await front.wait_closed()
            await target.wait_closed()


if __name__ == "__main__":
    unittest.main()
