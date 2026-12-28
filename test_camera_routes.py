import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from starlette.testclient import TestClient
from docker_service import make_app
from vpn_panel import VPNPanel, CameraRoutes
from vpn import route_agent as r

IP = "192.168.0.148"
REMOTE = "192.168.50.25"
MAIN = [
    {"dst": "default", "gateway": "192.168.139.1", "dev": "eth0"},
    {"dst": "192.168.139.0/24", "dev": "eth0", "prefsrc": "192.168.139.2"},
    {"dst": "192.168.50.0/24", "gateway": "10.121.15.1", "dev": "ztgjplueau"},
]
TS = [{"dst": "192.168.0.0/24", "dev": "tailscale0"},
      {"dst": "192.168.50.0/24", "dev": "tailscale0"}]


class SelectionTests(unittest.TestCase):
    def test_select_exact_path_for_each_camera(self):
        self.assertEqual(r.select_route(IP, "lan", MAIN), ("eth0","192.168.139.1",None))
        self.assertEqual(r.select_route(IP, "tailscale", TS), ("tailscale0",None,None))
        self.assertEqual(r.select_route(REMOTE, "zerotier", MAIN), ("ztgjplueau","10.121.15.1",None))
        self.assertEqual(r.select_route(REMOTE, "lan", MAIN), ("eth0","192.168.139.1",None))
        self.assertIsNone(r.select_route(IP,"zerotier",MAIN))
        self.assertIsNone(r.select_route(IP,"tailscale", [{"dst":"default","dev":"tailscale0"}]))

    def test_direct_link_preferred_over_default_and_ambiguous_route_rejected(self):
        direct={"dst":"192.168.0.0/24","dev":"enp2s0","prefsrc":"192.168.0.95"}
        self.assertEqual(r.select_route(IP,"lan",MAIN+[direct]), ("enp2s0",None,"192.168.0.95"))
        self.assertIsNone(r.select_route(IP,"lan",MAIN+[direct,dict(direct,dev="enp3s0")]))

    def test_only_exact_private_ipv4_routes(self):
        self.assertEqual(r.validate({"routes":{IP:"lan"}}),{IP:"lan"})
        for entry in ({"8.8.8.8":"lan"}, {"192.168.0.0/24":"lan"}, {IP:"auto"}, {IP:"; id"}, {"127.0.0.1":"lan"}):
            with self.assertRaises(ValueError):
                r.validate({"routes":entry})

    @patch("vpn.route_agent.run")
    @patch("vpn.route_agent.route_rules",return_value=[])
    @patch("vpn.route_agent.read_routes",side_effect=lambda table: MAIN if table=="main" else TS if table==52 else [])
    def test_rules_are_exact_and_dont_change_main_or_tailscale_table(self, read, rules, run):
        result=r.Manager().reconcile({IP:"lan",REMOTE:"zerotier"})
        self.assertEqual(result[IP]["interface"],"eth0")
        run.assert_any_call("-4","rule","add","pref",r.PREF,"to",IP+"/32","lookup",r.TABLE,"protocol",r.PROTO)
        run.assert_any_call("-4","route","replace",IP+"/32","table",r.TABLE,"proto",r.PROTO,"via","192.168.139.1","dev","eth0","onlink")
        self.assertEqual(run.call_count,4)

    @patch("vpn.route_agent.run")
    @patch("vpn.route_agent.route_rules",return_value=[{"priority":r.PREF,"table":"main","dst":IP}])
    @patch("vpn.route_agent.read_routes",return_value=[])
    def test_dont_overwrite_foreign_policy(self, read,rules,run):
        with self.assertRaises(RuntimeError):
            r.Manager().reconcile({IP:"lan"})
        run.assert_not_called()

    @patch("vpn.route_agent.run")
    @patch("vpn.route_agent.route_rules",return_value=[])
    @patch("vpn.route_agent.read_routes",return_value=[])
    def test_explicit_unavailable_route_fails_closed(self,read,rules,run):
        result=r.Manager().reconcile({IP:"tailscale"})
        self.assertEqual(result[IP]["state"],"unavailable")
        run.assert_any_call("-4","route","replace","unreachable",IP+"/32","table",r.TABLE,"proto",r.PROTO)

    @patch("vpn.route_agent.run")
    @patch("vpn.route_agent.route_rules",return_value=[{"priority":r.PREF,"table":str(r.TABLE),"dst":IP,"protocol":str(r.PROTO)}])
    @patch("vpn.route_agent.read_routes",return_value=[{"dst":IP,"type":"unreachable","protocol":str(r.PROTO)}])
    def test_auto_cleans_up_only_owned_entries(self,read,rules,run):
        r.Manager().reconcile({})
        run.assert_any_call("-4","rule","del","pref",r.PREF,"to",IP+"/32","lookup",r.TABLE,"protocol",r.PROTO)
        run.assert_any_call("-4","route","del","unreachable",IP+"/32","table",r.TABLE,"proto",r.PROTO)


class PanelTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.cam=Mock()
        self.cam.cfg=SimpleNamespace(ip=IP)
        self.cameras={"nursery":self.cam}
        self.panel=VPNPanel(self.root,8080,cameras=self.cameras)
        self.headers={"Authorization":"Bearer "+"a"*64}
        self.admin=self.headers|{"X-Momcozy-VPN-Admin":self.panel.admin_token.decode()}
        self.app=make_app(self.cameras,None,b"a"*64,8080,[],vpn=self.panel)

    @patch("vpn_panel.route_request",side_effect=lambda routes: {ip:{"mode":mode,"state":"applied","interface":"eth0"} for ip,mode in routes.items()})
    def test_save_requires_admin_and_configured_alias(self,request):
        with TestClient(self.app,base_url="http://127.0.0.1:8080") as c:
            payload={"camera_id":"nursery","mode":"lan"}
            self.assertEqual(c.post("/api/vpn/camera-route",headers=self.headers,json=payload).status_code,403)
            self.assertEqual(c.post("/api/vpn/camera-route",headers=self.admin,json={"camera_id":"8.8.8.8","mode":"lan"}).status_code,400)
            res=c.post("/api/vpn/camera-route",headers=self.admin,json=payload)
            self.assertEqual(res.status_code,200,res.text)
            self.assertEqual(res.json()["cameras"]["nursery"]["mode"],"lan")
            self.assertEqual(json.loads((self.root/"camera-routes.json").read_text()),{"nursery":{"ip":IP,"mode":"lan"}})
            self.assertEqual((self.root/"camera-routes.json").stat().st_mode&0o777,0o600)
            self.cam.request_restart.assert_called_once()
            self.assertEqual(CameraRoutes(self.root,self.cameras).desired,{"nursery":"lan"})
            # New IP cannot inherit a stale pin from reused alias.
            new=Mock();new.cfg=SimpleNamespace(ip=REMOTE)
            self.assertEqual(CameraRoutes(self.root,{"nursery":new}).desired,{})
            self.assertEqual(c.post("/api/vpn/camera-route",headers=self.admin,json={"camera_id":"nursery","mode":"auto"}).status_code,200)
            self.assertEqual(json.loads((self.root/"camera-routes.json").read_text()),{})
            self.assertEqual(self.cam.request_restart.call_count,2)

    def test_reconnect_requires_admin_and_targets_only_selected_camera(self):
        remote = Mock()
        remote.cfg = SimpleNamespace(ip=REMOTE)
        self.cameras["remote-nursery"] = remote
        path = "/api/platform/cameras/nursery/reconnect"
        with TestClient(self.app, base_url="http://127.0.0.1:8080") as c:
            self.assertEqual(c.post(path, json={}).status_code, 401)
            self.assertEqual(c.post(path, headers=self.headers, json={}).status_code, 403)
            self.assertEqual(c.post(path, headers=self.admin, json={"unknown":True}).status_code, 400)
            self.cam.request_restart.assert_not_called()
            res = c.post(path, headers=self.admin, json={})
            self.assertEqual(res.status_code, 202, res.text)
            self.assertEqual(res.json(), {"camera_id":"nursery", "reconnect_requested":True})
            self.assertEqual(c.post("/api/platform/cameras/not-configured/reconnect",
                                    headers=self.admin, json={}).status_code, 404)
        self.cam.request_restart.assert_called_once()
        remote.request_restart.assert_not_called()

    @patch("vpn_panel.route_request",side_effect=RuntimeError("unavailable"))
    def test_manager_unavailable_does_not_save(self,request):
        with TestClient(self.app,base_url="http://127.0.0.1:8080") as c:
            res=c.post("/api/vpn/camera-route",headers=self.admin,json={"camera_id":"nursery","mode":"lan"})
            self.assertEqual(res.status_code,503)
            self.assertFalse((self.root/"camera-routes.json").exists())


if __name__=="__main__":
    unittest.main()
