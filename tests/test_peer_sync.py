"""승인된 독립 업무 DB 두 곳의 연결·재시도·권한 변경을 가상 접수로 확인한다."""

import importlib.util
import json
import os
import socket
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pc"))
from dgpc import area, service, store


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class PeerSyncTest(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(
            importlib.util.find_spec("dgpc.peer_sync"), "기관망 PC 직접 동기화 서비스가 필요합니다."
        )
        from dgpc import peer_sync

        self.mod = peer_sync
        scratch = self.enterContext(tempfile.TemporaryDirectory())
        self.nodes = []
        for i in range(2):
            with patch.dict(
                os.environ,
                {
                    "DG_STATE": str(Path(scratch) / str(i)),
                    "DG_DB_KEY": "synthetic-peer-sync-test",
                    "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring",
                },
            ):
                db = store.connect(create=True)
            self.addCleanup(db.close)
            for dong in ("가상A동", "가상B동"):
                area.save_dong(db, {"name": dong})
            runtime = peer_sync.Runtime(db, threading.RLock(), interval=90)
            self.addCleanup(runtime.close)
            local = peer_sync.configure(
                db,
                {
                    "enabled": True,
                    "label": f"가상PC{i}",
                    "scope": "*" if i == 0 else "가상A동",
                    "host": "127.0.0.1",
                    "port": free_port(),
                },
            )
            self.nodes.append((db, runtime, local["card"]))
        self.a, self.b = self.nodes

    def pair(self):
        a, b = self.a, self.b
        self.mod.approve(a[0], {"card": b[2], "scope": "가상A동", "label": "가상 PC B"})
        self.mod.approve(b[0], {"card": a[2], "scope": "*", "label": "가상 본청"})

    def create(self, node, dong, name):
        return service.create_request(
            node[0],
            {
                "name": name,
                "phone": "01000000000",
                "address": "가상 시험로 10",
                "dong": dong,
                "items": [{"name": "가상 의자", "spec": "가상", "qty": 1}],
            },
        )

    def test_two_offline_intakes_reconnect_without_duplicates(self):
        a, b = self.a, self.b
        self.pair()
        x = self.create(a, "가상A동", "가상신청A")
        y = self.create(b, "가상A동", "가상신청B")
        self.create(a, "가상B동", "가상비공개")
        self.assertNotEqual(x["receipt_no"], y["receipt_no"])
        self.assertFalse(any(r["name"] == "가상신청A" for r in self.mod.shared_records(b[0], None, "")))
        a[1].listen()
        b[1].listen()
        for i, j in ((a, b), (b, a), (a, b), (b, a)):
            i[1].sync_one(j[2]["node_id"])
        remote = self.mod.shared_records(b[0], None, "")
        self.assertEqual([r["id"] for r in remote], [x["id"]])
        self.assertEqual(remote[0]["dong"], "가상A동")
        self.assertEqual(self.mod.shared_records(a[0], None, "")[0]["id"], y["id"])
        self.assertNotIn("PRIVATE KEY", json.dumps(self.mod.status(b[0])))
        self.mod.remove(b[0], a[2]["node_id"])
        self.assertEqual(self.mod.shared_records(b[0], None, ""), [])

    def test_scope_change_clears_cached_data_and_prevents_stale_replay(self):
        a, b = self.a, self.b
        self.pair()
        self.create(a, "가상A동", "가상민원")
        a[1].listen()
        b[1].listen()
        b[1].sync_one(a[2]["node_id"])
        self.assertEqual(len(self.mod.shared_records(b[0], None, "")), 1)
        self.mod.approve(a[0], {"card": b[2], "scope": "가상B동", "label": "가상 PC B"})
        b[1].sync_one(a[2]["node_id"])
        self.assertEqual(self.mod.shared_records(b[0], None, ""), [])
        self.mod.configure(b[0], {"enabled": False})
        self.assertFalse(self.mod.status(b[0])["enabled"])
        self.assertEqual(self.mod.shared_records(b[0], None, ""), [])

    def test_scope_transfer_retracts_response_already_prepared(self):
        self.pair()
        db, runtime, _ = self.a
        _, _, card = self.b
        item = self.create(self.a, "가상A동", "가상 전송 점검")
        query = {
            "version": 1,
            "after": 0,
            "scope": "가상A동",
            "issuer": card["issuer"],
            "epoch": "",
            "actions": [],
        }
        reply = runtime.exchange(card["node_id"], query)
        self.assertTrue(runtime.may_release(card["node_id"], query, reply))
        with patch.object(self.mod.privacy, "purge_candidates", return_value=[{"id": item["id"]}]):
            self.assertFalse(runtime.may_release(card["node_id"], query, reply))
        service.set_requests_dong(db, [item["id"]], "가상B동", "가상 이관")
        self.assertFalse(runtime.may_release(card["node_id"], query, reply))

    def test_automatic_introduction_capacity_and_withdrawal_before_send(self):
        from dgpc import peer_introductions as intro

        self.pair()
        db, runtime, _ = self.a
        recipient = self.b[2]
        ids = [f"{number:064x}" for number in range(1, intro.MAX_CARDS + 2)]
        db.executemany("""INSERT INTO peer_partner(node_id,cert_pem,issuer,label,host,port,scope,grant_epoch)
            VALUES(?,'synthetic',?,?,'127.0.0.1',8876,'*','test')""", [(key, key, "시험 지점") for key in ids])
        db.execute("UPDATE peer_partner SET state='OK',last_ok=datetime('now')")
        db.execute("INSERT INTO peer_intro_capability SELECT node_id,1 FROM peer_partner")
        db.execute("UPDATE peer_partner SET last_ok=NULL WHERE node_id=?", (ids[-1],))
        intro.set_automatic(db, {"enabled": True})
        query = {"version": 1, "after": 0, "scope": "가상A동", "issuer": recipient["issuer"], "epoch": "", "actions": [],
                 "want_introductions": True}
        reply = runtime.exchange(recipient["node_id"], query)
        self.assertEqual([card["node_id"] for card in reply["introductions"]], ids[:-1])
        self.assertTrue(all(card.keys() == intro.WIRE_FIELDS for card in reply["introductions"]))
        self.assertTrue(runtime.may_release(recipient["node_id"], query, reply))
        intro.set_automatic(db, {"enabled": False})
        self.assertFalse(runtime.may_release(recipient["node_id"], query, reply))
        db.execute("UPDATE peer_partner SET last_ok=datetime('now') WHERE node_id=?", (ids[-1],))
        intro.set_automatic(db, {"enabled": True})
        self.assertEqual(intro.outbound(db, recipient["node_id"]), [])
        intro.introduce(db, {"first": ids[0], "second": recipient["node_id"]})
        self.assertEqual([card["node_id"] for card in intro.outbound(db, recipient["node_id"])], [ids[0]])
        self.mod.configure(db, {"enabled": False})
        self.assertFalse(self.mod.status(db)["auto_introductions"])
        self.assertEqual(intro.outbound(db, recipient["node_id"]), [])

    def test_version_mismatch_calls_for_update_and_preserves_cursor(self):
        self.pair()
        db, runtime, card = self.a
        remote = self.b[2]
        future_query = {"version": 2, "issuer": remote["issuer"]}
        safe_reply = runtime.exchange(remote["node_id"], future_query)
        self.assertEqual(safe_reply, {"version": 1, "update_required": True})
        self.assertTrue(runtime.may_release(remote["node_id"], future_query, safe_reply))
        with patch.object(self.mod.peer_transport, "send", return_value={"version": 2}):
            with self.assertRaises(service.UserError):
                runtime.sync_one(remote["node_id"])
        self.assertEqual(self.mod.status(db)["peers"][0]["state"], "UPDATE_REQUIRED")
        self.assertEqual(self.mod.peer_records.received_cursor(db, remote["node_id"]), 0)
        self.create(self.b, "가상A동", "가상 자료 형식 점검")

        def newer_close(host, port, identity, certificate, query, **kwargs):
            envelope = self.b[1].exchange(card["node_id"], query)
            envelope["closing"]["v"] += 1
            return envelope

        with patch.object(self.mod.peer_transport, "send", side_effect=newer_close):
            with self.assertRaises(service.UserError):
                runtime.sync_one(remote["node_id"])
        self.assertEqual(self.mod.status(db)["peers"][0]["state"], "UPDATE_REQUIRED")
        self.assertEqual(self.mod.peer_records.received_cursor(db, remote["node_id"]), 0)
        self.assertEqual(self.mod.shared_records(db, None, ""), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
