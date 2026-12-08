"""기관망 접수 조회의 계정별 권한과 관리 경로를 실제 PC HTTP 서버에서 검증한다."""

import http.client
import importlib.util
import json
from urllib.parse import urlencode
import unittest
from unittest.mock import patch

from test_pc_session_revocation import SessionHTTPTestCase
from dgpc import area, peer_records, peer_sync, peer_transport, peer_numbers, service, users


class PeerAPITest(SessionHTTPTestCase):
    def get(self, path, cookie):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=8)
        try:
            connection.request("GET", "/api/" + path, headers={"Cookie": cookie, "X-DG-CSRF": "1"})
            res = connection.getresponse()
            return res.status, json.loads(res.read())
        finally:
            connection.close()

    def test_local_address_choices_are_scoped_to_this_pc_administrator(self):
        with patch("dgpc.peer_network.local_addresses", return_value=[{"host": "10.12.1.22", "interface": "이더넷"}]) as lookup:
            self.assertEqual(self.get("peer/local-addresses", self.worker_cookie)[0], 403)
            with patch("dgpc.server.same_machine", return_value=False):
                self.assertEqual(self.get("peer/local-addresses", self.admin_cookie)[0], 403)
                self.assertEqual(self.post("peer/auto-introduce", {"enabled": True}, self.admin_cookie)[0], 403)
            lookup.assert_not_called()
            code, response = self.get("peer/local-addresses", self.admin_cookie)
            self.assertEqual(code, 200, "로컬 운영 관리자에게 기관망 주소 후보를 제공합니다.")
            self.assertEqual(response["addresses"], lookup.return_value)
        self.assertFalse(self.get("peer/status", self.admin_cookie)[1]["enabled"])
        self.assertEqual(self.post("peer/auto-introduce", {"enabled": True}, self.admin_cookie)[0], 400)

    def test_number_pair_requires_local_admin_and_rechecks_confirmation_after_logout(self):
        from dgpc import server
        from test_peer_offices import port
        runtime = peer_sync.Runtime(self.con, server.LOCK)
        with patch.object(server, "PEER_RUNTIME", runtime):
            with patch.object(server, "same_machine", return_value=False):
                self.assertEqual(self.get("peer/pair", self.admin_cookie)[0], 403)
                self.assertEqual(self.post("peer/pair", {"action": "listen"}, self.admin_cookie)[0], 403)
            self.assertEqual(self.post("peer/pair", {"action": "listen"}, self.admin_cookie)[0], 400)
            local = peer_sync.configure(self.con, {"enabled": True, "label": "가상 PC", "host": "127.0.0.1", "port": port(), "scope": "*"})
            card = local["card"]
            code, result, _ = self.post("peer/pair", {"action": "listen"}, self.admin_cookie)
            self.assertEqual(code, 200)
            job = runtime.pairing.take((card["host"], card["port"], card["node_id"]))
            public = peer_transport.create_identity()
            remote = {k: public[k] for k in ("cert_pem", "node_id")}
            remote.update(host="127.0.0.1", port=port(), label="가상 상대", issuer=peer_numbers.issuer_for_node(remote["node_id"]))
            job.present(remote, "000286")
            self.assertEqual(self.post("peer/pair", {"action": "confirm", "id": result["id"], "code": "000286",
                                                    "matched": True, "scope": "*"}, self.admin_cookie)[1]["state"], "confirmed")
            self.assertEqual(self.post("logout", {}, self.admin_cookie)[0], 200)
            with self.assertRaises(ConnectionAbortedError):
                job.finish()
            self.assertEqual(peer_sync.status(self.con)["peers"], [])
            runtime.close()

    def test_staff_sees_only_assigned_dong_remote_receipts(self):
        a = area.save_dong(self.con, {"name": "가상A동"})
        b = area.save_dong(self.con, {"name": "가상B동"})
        users.create_user(
            self.con, "scope_office", "가상 담당", "DONG", "Synthetic-Scope-66", must_change=False, dong_ids=[a]
        )
        users.create_user(self.con, "team_peer", "가상팀", "FIELD", "Synthetic-Field-66", must_change=False)
        staff = self.login("scope_office", "Synthetic-Scope-66")
        field = self.login("team_peer", "Synthetic-Field-66")
        self.assertEqual(self.get("peer/status", staff)[0], 403)
        self.assertEqual(self.get("peer/pair", staff)[0], 403)
        for endpoint in ("peer/introduce", "peer/intro-dismiss", "peer/auto-introduce", "peer/pair"):
            self.assertEqual(self.post(endpoint, {}, staff)[0], 403)
        self.assertEqual(self.get("peer/records", field)[0], 403)
        self.assertEqual(self.post("peer/config", {"enabled": False}, self.worker_cookie)[0], 403)
        cfg = self.post(
            "peer/config",
            {"enabled": True, "label": "가상 본청", "scope": "*", "host": "127.0.0.1", "port": 18876},
            self.admin_cookie,
        )
        self.assertEqual(cfg[0], 200, cfg[1])
        ident = peer_transport.create_identity()
        node = ident["node_id"]
        card = {
            "node_id": node,
            "cert_pem": ident["cert_pem"],
            "host": "127.0.0.1",
            "port": 18877,
            "label": "가상 원본",
            "issuer": peer_numbers.issuer_for_node(node),
        }
        self.assertEqual(self.post("peer/approve", {"card": card, "scope": "*"}, self.admin_cookie)[0], 200)
        ids = [
            service.create_request(self.con, {**self.request_body(), "dong": d})["id"]
            for d in ("가상A동", "가상B동")
        ]
        batch = peer_records.export_changes(self.con, node, "*", 0)
        peer_records.apply_changes(self.con, node, "*", batch)
        self.con.execute("UPDATE peer_partner SET last_ok=?", (service.now(),))
        status, payload = self.get("peer/records", staff)
        self.assertEqual(status, 200)
        self.assertEqual([r["id"] for r in payload["records"]], [ids[0]])
        other = "peer/record?" + urlencode({"peer_id": node, "id": ids[1]})
        self.assertIn(self.get(other, staff)[0], (400, 403, 404))
        self.assertEqual(self.get(other, self.admin_cookie)[0], 200)
        self.assertEqual(
            self.post("peer/action", {"peer_id": node, "id": ids[1], "action": "cancel", "data": {}}, staff)[0],
            400,
        )
        users.set_user_dongs(
            self.con,
            self.con.execute("SELECT id FROM app_user WHERE username='scope_office'").fetchone()[0],
            [b],
        )
        self.assertEqual([r["id"] for r in self.get("peer/records", staff)[1]["records"]], [ids[1]])


class LocalNetworkChoicesTest(unittest.TestCase):
    def test_private_addresses_of_usable_interfaces_only(self):
        self.assertIsNotNone(importlib.util.find_spec("dgpc.peer_network"), "PC 자체의 업무망 주소를 판별해야 합니다.")
        from dgpc import peer_network
        ethernet = {"interface": "이더넷", "physical": True, "type": 6, "routed": False,
                    "addresses": ["10.12.1.22", "127.0.0.1", "169.254.1.1", "203.0.113.5", "10.12.1.22"]}
        records = [ethernet, {**ethernet, "interface": "WSL", "physical": False, "addresses": ["172.18.32.1"]},
                   {**ethernet, "interface": "기관 VPN", "physical": False, "routed": True, "addresses": ["10.20.3.5"]},
                   {**ethernet, "interface": "USB 휴대폰", "tether": True, "addresses": ["192.168.40.10"]},
                   {**ethernet, "interface": "Wi-Fi", "type": 71, "addresses": ["192.168.5.8"]}]
        self.assertCountEqual(peer_network.address_choices(records),
                              [{"host": "10.12.1.22", "interface": "이더넷"},
                               {"host": "10.20.3.5", "interface": "기관 VPN"},
                               {"host": "192.168.5.8", "interface": "Wi-Fi"}])


if __name__ == "__main__":
    unittest.main(verbosity=2)
