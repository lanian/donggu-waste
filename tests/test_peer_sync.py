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
        self.mod.remove(b[0], a[2]["node_id"], 1)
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

    def schedule_request(self, owner, requester, rid):
        """requester PC가 owner PC의 접수 사본을 보고 일정 변경을 요청해, owner PC의 검토 대기(받은 요청)에 들어가게 한다."""
        import datetime as dt

        from dgpc import core, peer_actions, users

        reviewer = users.create_user(owner[0], "peer_reviewer", "가상 검토자", "ADMIN", "peer-review-only-123")
        asker = users.create_user(requester[0], "peer_asker", "가상 요청자", "ADMIN", "peer-ask-only-123")
        owner[1].listen()
        requester[1].listen()
        requester[1].sync_one(owner[2]["node_id"])
        self.assertEqual([r["id"] for r in self.mod.shared_records(requester[0], None, "")], [rid])
        day = (dt.date.fromisoformat(core.today_kst()) + dt.timedelta(days=7)).isoformat()
        peer_actions.queue_action(
            requester[0], owner[2]["node_id"], rid, "SCHEDULE",
            {"planned_date": day, "code": "RESIDENT", "text": "가상 일정"},
            actor={"user_id": asker, "username": "peer_asker", "role": "ADMIN"},
        )
        requester[1].sync_one(owner[2]["node_id"])
        self.assertEqual(self.incoming(owner), ["PENDING"])
        return {"user_id": reviewer, "username": "peer_reviewer", "role": "ADMIN"}, day

    def incoming(self, node):
        return [r[0] for r in node[0].execute("SELECT status FROM peer_action WHERE direction='in'")]

    def review_id(self, node):
        """화면의 받은 요청 목록에 실제로 보이는 요청 하나."""
        from dgpc import peer_actions

        (action,) = [a for a in peer_actions.list_actions(node[0]) if a["direction"] == "in"]
        return action["id"]

    def sent(self, node):
        return [r[0] for r in node[0].execute("SELECT status FROM peer_action WHERE direction='out'")]

    def test_one_way_grant_keeps_incoming_request_for_review(self):
        from dgpc import peer_actions

        x, y = self.a, self.b  # x는 y에게 전체를 주고, y는 x에게 x 담당이 아닌 동만 준다 → x가 y에게서 받을 범위가 없다.
        x_card = self.mod.configure(
            x[0], {"enabled": True, "label": "가상PC0", "scope": "가상B동", "host": "127.0.0.1", "port": x[2]["port"]}
        )["card"]
        self.mod.approve(x[0], {"card": y[2], "scope": "*", "label": "가상 A동 PC"})
        self.mod.approve(y[0], {"card": x_card, "scope": "가상A동", "label": "가상 B동 PC"})
        x = (x[0], x[1], x_card)
        rid = self.create(x, "가상A동", "가상 일방 공유")["id"]
        reviewer, day = self.schedule_request(x, y, rid)
        x[1].sync_one(y[2]["node_id"])  # 주기 동기화와 같은 호출: y의 응답은 범위 없음(scope "")
        self.assertEqual(self.incoming(x), ["PENDING"])
        self.assertEqual(x[0].execute("SELECT count(*) FROM peer_action_receipt").fetchone()[0], 0)
        y[1].sync_one(x[2]["node_id"])
        self.assertEqual(self.sent(y), ["PENDING"])
        result = peer_actions.decide(x[0], self.review_id(x), reviewer, True, "")
        self.assertEqual((result["status"], result["applied"]), ("APPROVED", True))
        self.assertEqual(x[0].execute("SELECT planned_date FROM request WHERE id=?", (rid,)).fetchone()[0], day)
        y[1].sync_one(x[2]["node_id"])
        self.assertEqual(self.sent(y), ["APPROVED"])

    def test_no_overlap_reply_still_drops_what_came_from_that_peer(self):
        a, b = self.a, self.b
        self.pair()
        rid = self.create(a, "가상A동", "가상 범위 축소")["id"]
        self.schedule_request(a, b, rid)
        self.mod.approve(a[0], {"card": b[2], "scope": "가상B동", "label": "가상 PC B"})  # 준 범위가 바뀌면 받은 요청도 지운다.
        self.assertEqual(self.incoming(a), [])
        b[1].sync_one(a[2]["node_id"])  # b가 받을 범위가 없어졌다: 사본과 그 사본으로 보낸 요청을 지운다.
        self.assertEqual(self.mod.shared_records(b[0], None, ""), [])
        self.assertEqual(self.sent(b), [])

    def test_long_silence_keeps_incoming_request_for_review(self):
        from dgpc import peer_actions

        a, b = self.a, self.b
        self.pair()
        mine = self.create(a, "가상A동", "가상 오래 끊김")["id"]
        self.create(b, "가상A동", "가상 받은 사본")
        reviewer, day = self.schedule_request(a, b, mine)
        a[1].sync_one(b[2]["node_id"])
        self.assertEqual(len(self.mod.shared_records(a[0], None, "")), 1)
        b[1].close()
        a[0].execute("UPDATE peer_partner SET last_ok='2020-01-01T00:00:00+00:00'")
        with patch.object(a[1]._wake, "wait", side_effect=lambda timeout: a[1]._stop.set()):
            a[1]._loop()  # 30일 넘게 받지 못한 상대: 받은 사본만 지운다.
        self.assertEqual(a[0].execute("SELECT count(*) FROM peer_record_received").fetchone()[0], 0)
        self.assertEqual(self.incoming(a), ["PENDING"])
        self.assertEqual(peer_actions.decide(a[0], self.review_id(a), reviewer, True, "")["status"], "APPROVED")
        self.assertEqual(a[0].execute("SELECT planned_date FROM request WHERE id=?", (mine,)).fetchone()[0], day)

    def test_rejected_data_is_told_apart_from_a_connection_problem(self):
        self.pair()
        db, runtime, card = self.a
        remote = self.b[2]

        def broken_figures(host, port, identity, certificate, query, **kwargs):
            envelope = self.b[1].exchange(card["node_id"], query)
            envelope["closing"]["days"] = "가상 깨진 값"
            return envelope

        with patch.object(self.mod.peer_transport, "send", side_effect=broken_figures):
            with self.assertRaisesRegex(service.UserError, "받은 자료"):
                runtime.sync_one(remote["node_id"])
        peer = self.mod.status(db)["peers"][0]
        self.assertEqual(peer["state"], "WAITING")
        self.assertIn("받은 자료", peer["message"])
        self.assertNotIn("주소", peer["message"])
        with patch.object(self.mod.peer_transport, "send", side_effect=self.mod.peer_transport.NoAnswer()):
            with self.assertRaisesRegex(service.UserError, "기관망 주소"):
                runtime.sync_one(remote["node_id"])
        self.assertIn("기관망 주소", self.mod.status(db)["peers"][0]["message"])

    def restored_twin(self):
        """백업에서 되살린 동 PC를 새 인증서로 다시 연결한 상황: 본청은 지금까지의 사본을 새 상대에게서도 받아 두었다."""
        db, old = self.a[0], self.b[2]["node_id"]
        ident = self.mod.peer_transport.create_identity()
        node = ident["node_id"]
        self.mod.approve(db, {"scope": "*", "label": "가상 복원 PC", "card": {
            "node_id": node, "cert_pem": ident["cert_pem"], "host": "127.0.0.1", "port": free_port(),
            "issuer": self.mod.peer_numbers.issuer_for_node(node)}})
        db.execute("INSERT INTO peer_record_cursor SELECT ?,scope,seq FROM peer_record_cursor WHERE peer_id=?", (node, old))
        db.execute("""INSERT INTO peer_record_received SELECT ?,rid,seq,dong,received_at,record_json,lineage
            FROM peer_record_received WHERE peer_id=?""", (node, old))
        db.execute("UPDATE peer_partner SET state='OK',last_ok=? WHERE node_id=?", (service.now(), node))
        return node

    def blocked(self, call):
        """마지막 남은 사본 때문에 막힌 요청의 안내 자료. 이름·연락처·주소는 싣지 않는다."""
        with self.assertRaises(service.StaleError) as caught:
            call()
        lost = caught.exception.info["lost"]
        self.assertEqual(lost["count"], len(lost["items"]))
        for private in ("가상 신청", "가상 시험로", "01000000000"):
            self.assertNotIn(private, json.dumps([str(caught.exception), lost], ensure_ascii=False))
        return lost

    def test_removing_replaced_pc_stops_at_copies_nobody_else_has(self):
        a, b = self.a, self.b
        db, old = a[0], b[2]["node_id"]
        self.pair()
        same = self.create(b, "가상A동", "가상 신청 그대로")
        paid = self.create(b, "가상A동", "가상 신청 납부")
        b[1].listen()
        a[1].sync_one(old)
        twin = self.restored_twin()
        service.add_payment(b[0], paid["id"], {"kind": "PAY", "amount": 7000, "method": "현장 현금"})
        late = self.create(b, "가상A동", "가상 신청 백업 뒤")
        a[1].sync_one(old)
        lost = self.blocked(lambda: self.mod.remove(db, old))
        self.assertEqual({(x["receipt_no"], x["only"], x["paid_total"]) for x in lost["items"]},
                         {(paid["receipt_no"], False, 7000), (late["receipt_no"], True, 0)})
        self.assertEqual({x["source"] for x in lost["items"]}, {"가상 PC B"})
        self.assertEqual(len(self.mod.shared_records(db, None, "")), 5, "막힌 해제는 사본을 지우지 않는다")
        for wrong in (True, 1, "2"):
            self.blocked(lambda: self.mod.remove(db, old, wrong))
        self.mod.remove(db, old, 2)
        self.assertEqual({r["id"] for r in self.mod.shared_records(db, None, "")}, {same["id"], paid["id"]})
        detail = db.execute("SELECT detail FROM audit_log WHERE entity='peer' AND action='REMOVE'").fetchone()[0]
        self.assertEqual(json.loads(detail), {"lost": 2})
        self.assertEqual(self.blocked(lambda: self.mod.remove(db, twin))["count"], 2)

    def test_scope_change_and_disable_stop_at_the_same_copies(self):
        a, b = self.a, self.b
        db, old = a[0], b[2]["node_id"]
        self.pair()
        self.create(b, "가상A동", "가상 신청 하나")
        b[1].listen()
        a[1].sync_one(old)
        self.restored_twin()
        config = {"enabled": True, "label": "가상PC0", "scope": "가상A동", "host": "127.0.0.1", "port": a[2]["port"]}
        # 두 상대에게 같은 접수가 있어도 모두 지우므로 접수 한 건으로 센다.
        self.assertEqual(self.blocked(lambda: self.mod.configure(db, config))["count"], 1)
        self.assertEqual(self.blocked(lambda: self.mod.configure(db, {"enabled": False}))["count"], 1)
        self.assertEqual(self.mod.status(db)["scope"], "*")
        self.assertTrue(self.mod.status(db)["enabled"])
        self.assertEqual(self.mod.configure(db, {**config, "scope": "*", "label": "이름만 바꿈"})["label"], "이름만 바꿈")
        card = {k: b[2][k] for k in ("node_id", "cert_pem", "host", "port", "issuer")}
        self.mod.approve(db, {"card": card, "scope": "가상B동", "label": "가상 PC B"})  # 같은 접수를 다른 상대에게서도 받아 두었다
        self.mod.configure(db, {"enabled": False, "confirm_lost": 1})
        self.assertEqual(self.mod.shared_records(db, None, ""), [])
        self.assertFalse(self.mod.status(db)["enabled"])

    def test_own_original_is_not_counted_as_a_last_copy(self):
        self.pair()
        db, node = self.a[0], self.b[2]["node_id"]
        mine = self.create(self.a, "가상A동", "가상 신청 원본")
        batch = self.mod.peer_records.export_changes(db, node, "*", 0)
        self.mod.peer_records.apply_changes(db, node, "*", batch)
        self.assertEqual(self.mod.remove(db, node)["peers"], [])
        self.assertEqual(db.execute("SELECT id FROM request").fetchall(), [(mine["id"],)])


if __name__ == "__main__":
    unittest.main(verbosity=2)
