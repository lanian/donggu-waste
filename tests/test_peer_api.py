"""기관망 접수 조회의 계정별 권한과 관리 경로를 실제 PC HTTP 서버에서 검증한다."""

import http.client
import json
from urllib.parse import urlencode
import unittest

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
        for endpoint in ("peer/introduce", "peer/intro-dismiss"):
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
