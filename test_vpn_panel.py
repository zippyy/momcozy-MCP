import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch, AsyncMock

from starlette.testclient import TestClient
from docker_service import make_app
from vpn_panel import VPNPanel, overlay_addresses
from vpn import vpn_agent


class BrokerTests(unittest.TestCase):
    def test_reject_unsupported_command_and_injection(self):
        for provider, payload in [
            ("tailscale", {"action":"exec", "command":"id"}),
            ("tailscale", {"action":"routes","enabled":"true"}),
            ("tailscale", {"action":"connect","args":["--advertise-exit-node"]}),
            ("zerotier", {"action":"join","network":"0123456789abcde;"}),
            ("zerotier", {"action":"routes","enabled":True,"network":"--help"}),
        ]:
            with patch("vpn.vpn_agent.cli") as cli:
                with self.assertRaises(ValueError):
                    vpn_agent.dispatch(provider,payload)
                cli.assert_not_called()

    @patch("vpn.vpn_agent.load")
    def test_only_admin_gets_auth_url_and_no_peer_data(self, load):
        load.return_value = {"BackendState":"NeedsLogin","AuthURL":"https://login.tailscale.com/a/test","Peer":{"secret":"private"}}
        self.assertNotIn("auth_url", vpn_agent.status("tailscale", False))
        self.assertEqual(vpn_agent.status("tailscale", True)["auth_url"], load.return_value["AuthURL"])
        self.assertNotIn("Peer", vpn_agent.status("tailscale", True))
        for url in ("http://login.tailscale.com/a/test","https://login.tailscale.com.evil/a/test","https://login.tailscale.com@evil/a/test"):
            self.assertIsNone(vpn_agent.auth_url(url))

    @patch("vpn.vpn_agent.status", return_value={})
    @patch("vpn.vpn_agent.cli")
    def test_zerotier_join_private_policy(self, cli, status):
        cli.return_value.returncode = 0
        nid="0123456789abcdef"
        vpn_agent.dispatch("zerotier", {"action":"join","network":nid})
        self.assertEqual(cli.call_args_list[0].args[0], ["zerotier-cli","join",nid])
        for arg in ("allowDefault=0","allowGlobal=0","allowDNS=0","allowManaged=1"):
            cli.assert_any_call(["zerotier-cli","set",nid,arg])

    @patch("vpn_panel.address_interfaces",return_value={"192.168.0.1":["eth0"],"100.85.2.3":["tailscale0"],"10.9.8.7":["ztabc"],"10.0.0.1":["eth0","ztabc"]})
    def test_only_overlay_addresses(self, interfaces):
        self.assertEqual(overlay_addresses(),{"100.85.2.3":"tailscale","10.9.8.7":"zerotier"})


class PanelTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.panel=VPNPanel(self.root,8080)
        self.headers={"Authorization":"Bearer "+"a"*64}
        self.admin=self.headers | {"X-Momcozy-VPN-Admin":self.panel.admin_token.decode()}
        self.app=make_app({"nursery":SimpleNamespace(cfg=SimpleNamespace(ip="192.168.0.148"))},
                          None,b"a"*64,8080,[],vpn=self.panel)

    def test_admin_token_private_and_persistent(self):
        self.assertEqual(self.panel.token_path.stat().st_mode & 0o777,0o600)
        self.assertEqual(VPNPanel(self.root,8080).admin_token,self.panel.admin_token)

    @patch("vpn_panel.agent_request",return_value={"managed":True,"state":"Running"})
    def test_auth_and_scope(self, request):
        with TestClient(self.app,base_url="http://127.0.0.1:8080") as c:
            self.assertEqual(c.get("/api/vpn").status_code,401)
            self.assertFalse(c.get("/api/vpn",headers=self.headers).json()["admin"])
            self.assertTrue(c.get("/api/vpn",headers=self.admin).json()["admin"])
            action={"provider":"tailscale","action":"connect"}
            self.assertEqual(c.post("/api/vpn/action",headers=self.headers,json=action).status_code,403)
            self.assertEqual(c.post("/api/vpn/action",headers=self.admin,json=action).status_code,200)
            request.assert_called_with("tailscale",{"action":"connect"})
            self.assertEqual(c.post("/api/vpn/action",headers=self.admin|{"Origin":"https://evil.example"},json=action).status_code,421)
            self.assertEqual(c.post("/api/vpn/route",headers=self.headers,json={"camera_id":"8.8.8.8"}).status_code,400)
            with patch("docker_service.route_check",return_value={"tcp_6668":True}) as check:
                self.assertEqual(c.post("/api/vpn/route",headers=self.headers,json={"camera_id":"nursery"}).status_code,200)
                check.assert_called_once_with("192.168.0.148")

    @patch("vpn_panel.overlay_interface",return_value="tailscale0")
    @patch("vpn_panel.serve_ip",new_callable=AsyncMock)
    def test_persist_and_live_host_allowlist(self, relay, interface):
        ip="100.80.1.2"
        mcp_headers=self.headers|{"Accept":"application/json, text/event-stream","Content-Type":"application/json","Host":ip+":8080"}
        body={"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"test","version":"1"}}}
        with TestClient(self.app,base_url="http://127.0.0.1:8080") as c:
            self.assertEqual(c.post("/mcp",headers=mcp_headers,json=body).status_code,421)
            self.assertEqual(c.post("/api/vpn/access",headers=self.admin,json={"addresses":[ip]}).status_code,200)
            self.assertEqual(json.loads(self.panel.path.read_text()),[ip])
            self.assertEqual(c.get("/",headers={"Host":ip+":8080"}).status_code,200)
            self.assertEqual(c.post("/mcp",headers=mcp_headers,json=body).status_code,200)
            self.assertEqual(c.post("/api/vpn/access",headers=self.admin,json={"addresses":[]}).status_code,200)
            self.assertEqual(c.get("/",headers={"Host":ip+":8080"}).status_code,421)
            self.assertEqual(c.post("/mcp",headers=mcp_headers,json=body).status_code,421)
            self.assertEqual(c.post("/api/vpn/access",headers=self.admin,json={"addresses":["8.8.8.8"]}).status_code,400)

    def test_legacy_setting_disables_edit(self):
        self.assertFalse(VPNPanel(self.root,8080,legacy="100.80.1.2").editable)
        self.assertFalse(VPNPanel(self.root,8080,bind="0.0.0.0").editable)


if __name__=="__main__":
    unittest.main()
