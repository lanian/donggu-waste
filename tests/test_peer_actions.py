"""동간 업무 요청·응답. 임시 SQLCipher DB 두 곳(원본 PC·요청 PC)과 가상 접수만 사용한다."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "pc"))

from dgpc import area, core, intake, ops, payments, peer_actions, peer_records, privacy, service, store, users

A, B = "가상솔동", "가상별동"
OWNER, REQUESTER, OTHER = "fixture-owner", "fixture-requester", "fixture-other"
DAY, NEXT = "2098-03-02", "2098-03-09"
PASSWORD = "peer-action-test-only-123"
PRIVATE = ("가상주민", "01000000001", "가상도로", "공유 제외")
DEFAULT = object()


class PeerActionTests(unittest.TestCase):
    def setUp(self):
        self.pa, self.records = peer_actions, peer_records
        temp = self.enterContext(tempfile.TemporaryDirectory(prefix="dg-peer-actions-"))
        self.root = Path(temp)
        self.enterContext(patch.dict(os.environ, {"DG_DB_KEY": "peer-actions-synthetic-only", "DG_STATE": temp}))
        token = core.ACTOR.set("fixture-system")
        self.addCleanup(core.ACTOR.reset, token)
        self.owner, self.req = self.database("owner"), self.database("requester")
        for con in (self.owner, self.req):
            area.save_dong(con, {"name": A})
            area.save_dong(con, {"name": B})
        self.fee = next(x for x in service.FEE_ROWS.values() if x["status"] == "CONFIRMED" and x["price"] > 0)
        self.partner(self.owner, REQUESTER, A)   # 원본 PC는 요청 PC에 가상솔동만 허용
        self.partner(self.req, OWNER, "*")
        self.admin = self.user(self.owner, "owner_admin", "ADMIN")
        self.intake_user = self.user(self.owner, "owner_intake", "INTAKE")
        self.lead = self.user(self.owner, "owner_lead", "LEAD")
        self.dong_a = self.user(self.owner, "owner_dong_a", "DONG", [A])
        self.dong_b = self.user(self.owner, "owner_dong_b", "DONG", [B])
        self.clerk = self.user(self.req, "req_clerk", "DONG", [A])
        self.clerk_b = self.user(self.req, "req_clerk_b", "DONG", [B])
        self.req_admin = self.user(self.req, "req_admin", "ADMIN")

    # ------------------------------------------------------------ 가상 자료
    def database(self, name):
        with patch.dict(os.environ, {"DG_STATE": str(self.root / name)}):
            con = store.connect(create=True)
        self.addCleanup(con.close)
        self.pa.setup_schema(con)   # 여러 번 불러도 같은 결과
        con.execute("""INSERT INTO peer_local(id,enabled,node_id,cert_pem,key_pem,label,scope,host,port)
                       VALUES(1,1,?,?,?,?,?,?,?)""", ("fixture-" + name, "cert", "key", "가상 PC", "*", "127.0.0.1", 1))
        return con

    def partner(self, con, node, scope):
        con.execute("""INSERT INTO peer_partner(node_id,cert_pem,issuer,label,host,port,scope,grant_epoch,last_ok)
                       VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(node_id) DO UPDATE SET scope=excluded.scope""",
                    (node, "cert", "issuer-" + node, "가상 상대", "127.0.0.1", 1, scope, "epoch", core.now()))

    def user(self, con, username, role, dongs=None):
        ids = [core.one(con, "SELECT id FROM dong WHERE name=?", (d,))["id"] for d in dongs or []]
        uid = users.create_user(con, username, "가상 " + username, role, PASSWORD, dong_ids=ids or None)
        return {"user_id": uid, "username": username, "role": role}

    def request(self, suffix="솔", dong=A):
        return intake.create_request(self.owner, {
            "name": "가상주민" + suffix, "phone": "01000000001", "address": "가상도로 " + suffix, "dong": dong,
            "memo": "공유 제외 사무실 메모", "planned_date": DAY, "items": [{"fee_rate_id": self.fee["id"], "qty": 2}]})["id"]

    def mirror(self, scope=A):
        after = self.records.received_cursor(self.req, OWNER)
        self.records.apply_changes(self.req, OWNER, scope, self.records.export_changes(self.owner, REQUESTER, scope, after))

    def queue(self, rid, action="SCHEDULE", data=DEFAULT, actor=DEFAULT):
        data = {"planned_date": NEXT, "code": "RESIDENT", "text": "가상 일정 요청"} if data is DEFAULT else data
        return self.pa.queue_action(self.req, OWNER, rid, action, data, actor=self.clerk if actor is DEFAULT else actor)

    def exchange(self, scope=A, *, peer=REQUESTER, commands=None, mirror=None):
        sent = json.loads(json.dumps(self.pa.outbound(self.req, OWNER) if commands is None else commands, ensure_ascii=False))
        with core.tx(self.owner):
            replies = self.pa.handle_incoming(self.owner, peer, scope, sent)
        wire = json.dumps(replies, ensure_ascii=False)
        self.mirror(mirror or scope)
        with core.tx(self.req):
            self.pa.accept_replies(self.req, OWNER, json.loads(wire))
        return sent, replies

    def source(self, rid):
        return core.one(self.owner, "SELECT * FROM request WHERE id=?", (rid,))

    def incoming(self, action_id):
        return next(x for x in self.pa.list_actions(self.owner) if x["direction"] == "in" and x["id"] == action_id)

    def outgoing(self, action_id):
        return next(x for x in self.pa.list_actions(self.req) if x["direction"] == "out" and x["id"] == action_id)

    def todo(self, con):
        """첫 화면 '처리할 일'의 받은 요청(건수·가장 오래된 날)."""
        item = next(i for i in ops.pending(con)["items"] if i["key"] == "peer_requests")
        return item["count"], item["oldest"]

    def as_actor(self, user):
        token = core.ACTOR.set(user["username"])
        self.addCleanup(core.ACTOR.reset, token)

    # ------------------------------------------------------------ 큐 → 검토 → 명시 승인
    def test_request_waits_in_queue_until_owner_explicitly_approves(self):
        rid = self.request()
        self.mirror()
        seen = self.records.get_received(self.req, OWNER, rid)
        queued = self.queue(rid)
        self.assertEqual((queued["status"], queued["action"], queued["request_id"], queued["base_revision"]),
                         ("QUEUED", "SCHEDULE", rid, seen["revision"]))
        self.assertEqual(self.req.execute("SELECT count(*) FROM request").fetchone()[0], 0)  # 요청 PC는 원본을 만들지 않는다
        sent, replies = self.exchange()
        self.assertEqual(set(sent[0]), {"id", "request_id", "action", "data", "base_revision", "base_req_ver", "actor", "created_at"})
        self.assertEqual((sent[0]["base_revision"], sent[0]["base_req_ver"], sent[0]["actor"]), (seen["revision"], seen["req_ver"], "req_clerk"))
        self.assertEqual([(r["id"], r["status"]) for r in replies], [(queued["id"], "PENDING")])
        self.assertEqual(set(replies[0]), {"id", "status", "reason", "at"})
        before = self.source(rid)
        self.assertEqual((before["planned_date"], before["req_ver"]), (DAY, seen["req_ver"]))  # 도착만으로는 반영하지 않는다
        row = self.incoming(queued["id"])
        self.assertEqual((row["peer_id"], row["status"], row["label"], row["auto"], row["dong"], row["data"]["planned_date"],
                          row["current"]["planned_date"], row["stale"]), (REQUESTER, "PENDING", "일정 변경", True, A, NEXT, DAY, False))
        self.assertEqual(self.outgoing(queued["id"])["status"], "PENDING")
        self.assertEqual((row["peer_label"], self.outgoing(queued["id"])["peer_label"]), ("가상 상대", "가상 상대"))
        self.assertEqual((self.todo(self.owner), self.todo(self.req)), ((1, core.today_kst()), (0, None)))
        self.assertEqual([c["id"] for c in self.pa.outbound(self.req, OWNER)], [queued["id"]])  # 최종 결과를 받을 때까지 다시 묻는다

        self.as_actor(self.intake_user)
        done = self.pa.decide(self.owner, queued["id"], self.intake_user, True, "")
        self.assertEqual((done["status"], done["applied"], done["manual"]), ("APPROVED", True, False))
        self.assertEqual(self.todo(self.owner), (0, None))
        after = self.source(rid)
        self.assertEqual((after["planned_date"], after["req_ver"]), (NEXT, before["req_ver"] + 1))
        version = core.one(self.owner, "SELECT reason FROM request_version WHERE request_id=? AND req_ver=?", (rid, before["req_ver"]))
        self.assertIn("예정일 변경", version["reason"])  # 기존 일정 변경 로직의 버전 보존을 거쳤다
        log = core.rows(self.owner, "SELECT action,actor FROM audit_log WHERE entity='request' AND entity_id=? ORDER BY id", (rid,))
        self.assertEqual((log[-1]["action"], log[-1]["actor"]), ("RESCHEDULE", "owner_intake"))
        with self.assertRaises(core.UserError):
            self.pa.decide(self.owner, queued["id"], self.intake_user, True, "")
        _, replies = self.exchange()   # 같은 명령이 다시 와도 한 번만 반영
        self.assertEqual(replies[0]["status"], "APPROVED")
        self.assertEqual(self.source(rid)["req_ver"], before["req_ver"] + 1)
        self.assertEqual(self.outgoing(queued["id"])["status"], "APPROVED")
        self.assertEqual(self.pa.outbound(self.req, OWNER), [])
        self.assertEqual(self.records.get_received(self.req, OWNER, rid)["planned_date"], NEXT)

    def test_transfer_and_cancel_use_existing_business_logic(self):
        rid, gone = self.request(), self.request("취소")
        self.mirror()
        move = self.queue(rid, "DONG", {"dong": B, "reason": "가상 관할 정정"})
        cancel = self.queue(gone, "CANCEL", {"code": "RESIDENT", "reason": "가상 취소 요청"})
        self.exchange()
        self.as_actor(self.admin)
        with self.assertRaises(core.UserError):   # 담당 동 이관은 접수 담당·관리자만
            self.pa.decide(self.owner, move["id"], self.dong_a, True, "")
        self.assertEqual(self.incoming(move["id"])["status"], "PENDING")
        self.assertEqual(self.pa.decide(self.owner, cancel["id"], self.dong_a, True, "")["status"], "APPROVED")
        cancelled = self.source(gone)
        self.assertEqual((cancelled["status"], cancelled["cancel_code"]), ("CANCELLED", "RESIDENT"))
        self.assertEqual(self.pa.decide(self.owner, move["id"], self.admin, True, "가상 승인 메모")["status"], "APPROVED")
        self.assertEqual(self.source(rid)["dong"], B)
        actions = [r["action"] for r in core.rows(self.owner, "SELECT action FROM audit_log WHERE entity='request' AND entity_id=?", (rid,))]
        self.assertIn("SET_DONG", actions)
        _, replies = self.exchange()
        self.assertEqual({r["id"]: r["status"] for r in replies}, {move["id"]: "APPROVED", cancel["id"]: "APPROVED"})
        with self.assertRaises(KeyError):   # 이관된 접수는 요청 PC의 허용 범위(가상솔동)에서 빠진다
            self.records.get_received(self.req, OWNER, rid)

    def test_reject_needs_reason_and_changes_nothing(self):
        rid = self.request()
        self.mirror()
        queued = self.queue(rid)
        self.exchange()
        with self.assertRaises(core.UserError):
            self.pa.decide(self.owner, queued["id"], self.intake_user, False, "  ")
        with self.assertRaises(core.UserError):
            self.pa.decide(self.owner, queued["id"], self.intake_user, "yes", "가상 사유")
        done = self.pa.decide(self.owner, queued["id"], self.intake_user, False, "가상 반려 사유")
        self.assertEqual((done["status"], done["applied"]), ("REJECTED", False))
        self.assertEqual(self.source(rid)["planned_date"], DAY)
        _, replies = self.exchange()
        self.assertEqual((replies[0]["status"], replies[0]["reason"]), ("REJECTED", "가상 반려 사유"))
        row = self.outgoing(queued["id"])
        self.assertEqual((row["status"], row["reason"]), ("REJECTED", "가상 반려 사유"))
        self.queue(rid)   # 끝난 뒤에는 같은 종류를 다시 요청할 수 있다

    # ------------------------------------------------------------ 동시 수정·중복 명령
    def test_concurrent_change_keeps_original_text_and_marks_conflict(self):
        early, late, paid = self.request("도착전"), self.request("도착후"), self.request("수납")
        self.mirror()
        first, second, third = self.queue(early), self.queue(late), self.queue(paid)
        intake.reschedule_requests(self.owner, [early], "2098-04-01", "OTHER", "가상 원본 변경")
        _, replies = self.exchange()
        status = {r["id"]: r for r in replies}
        self.assertEqual((status[first["id"]]["status"], status[second["id"]]["status"]), ("CONFLICT", "PENDING"))
        self.assertTrue(status[first["id"]]["reason"])
        row = self.incoming(first["id"])
        self.assertEqual((row["status"], row["data"]["planned_date"], row["data"]["text"]), ("CONFLICT", NEXT, "가상 일정 요청"))
        with self.assertRaises(core.UserError):
            self.pa.decide(self.owner, first["id"], self.intake_user, True, "")
        self.assertEqual(self.source(early)["planned_date"], "2098-04-01")

        intake.set_requests_dong(self.owner, [late], A, "")   # 변화 없음: 충돌 아님
        intake.reschedule_requests(self.owner, [late], "2098-04-02", "OTHER", "가상 원본 변경")
        self.assertTrue(self.incoming(second["id"])["stale"])
        done = self.pa.decide(self.owner, second["id"], self.intake_user, True, "")
        self.assertEqual((done["status"], done["applied"]), ("CONFLICT", False))
        self.assertEqual(self.source(late)["planned_date"], "2098-04-02")
        self.assertEqual(self.incoming(second["id"])["data"]["planned_date"], NEXT)

        # 접수 버전은 그대로여도 수납이 바뀌면 요청 PC가 본 자료와 다르다
        payments.add_payment(self.owner, paid, {"amount": self.fee["price"], "method": "현장 현금"})
        self.assertEqual(self.pa.decide(self.owner, third["id"], self.intake_user, True, "")["status"], "CONFLICT")
        self.assertEqual(self.source(paid)["planned_date"], DAY)
        _, replies = self.exchange()
        self.assertEqual({r["status"] for r in replies}, {"CONFLICT"})
        self.assertEqual({self.outgoing(x["id"])["status"] for x in (first, second, third)}, {"CONFLICT"})

    def test_same_id_with_other_payload_is_preserved_as_conflict(self):
        rid = self.request()
        self.mirror()
        queued = self.queue(rid)
        sent, _ = self.exchange()
        _, again = self.exchange(commands=sent)
        self.assertEqual(again[0]["status"], "PENDING")
        self.assertEqual(self.owner.execute("SELECT count(*) FROM peer_action").fetchone()[0], 1)
        changed = [{**sent[0], "data": {**sent[0]["data"], "planned_date": "2098-05-05"}}]
        _, replies = self.exchange(commands=changed)
        self.assertEqual(replies[0]["status"], "CONFLICT")
        row = self.incoming(queued["id"])
        self.assertEqual((row["status"], row["data"]["planned_date"], row["conflict"]["data"]["planned_date"]),
                         ("CONFLICT", NEXT, "2098-05-05"))
        self.assertEqual(self.source(rid)["planned_date"], DAY)
        _, replies = self.exchange(peer=OTHER, scope="*", commands=sent, mirror=A)   # 다른 상대가 같은 번호를 써도 섞이지 않는다
        self.assertEqual(replies[0]["status"], "REJECTED")
        self.assertEqual(self.incoming(queued["id"])["peer_id"], REQUESTER)

    def test_duplicate_request_is_blocked_while_one_is_waiting(self):
        rid = self.request()
        self.mirror()
        self.queue(rid)
        with self.assertRaises(core.UserError):
            self.queue(rid)
        self.queue(rid, "CANCEL", {"code": "RESIDENT", "reason": ""})   # 다른 종류는 따로 요청할 수 있다

    # ------------------------------------------------------------ 범위·형식·개인정보
    def test_scope_and_shape_are_checked_before_anything_is_stored(self):
        inside, outside = self.request(), self.request("별동", B)
        self.mirror()
        ok = self.queue(inside)
        sent = json.loads(json.dumps(self.pa.outbound(self.req, OWNER)))
        # 허용 범위(가상솔동) 밖 접수·없는 접수·모르는 종류·정해지지 않은 항목을 실은 명령을 상대가 보낸 경우
        hidden = {**sent[0], "id": "00000000-0000-4000-8000-000000000000", "request_id": outside}
        ghost = {**sent[0], "id": "00000000-0000-4000-8000-000000000001", "request_id": "fixture-missing"}
        future = {**sent[0], "id": "00000000-0000-4000-8000-000000000002", "action": "FUTURE_KIND"}
        extra = {**sent[0], "id": "00000000-0000-4000-8000-000000000003", "data": {**sent[0]["data"], "name": "가상주민"}}
        _, replies = self.exchange(A, commands=sent + [hidden, ghost, future, extra])
        status = {r["id"]: r for r in replies}
        self.assertEqual(status[ok["id"]]["status"], "PENDING")
        for key in (hidden["id"], ghost["id"], future["id"], extra["id"]):
            self.assertEqual(status[key]["status"], "REJECTED")
        self.assertEqual(status[hidden["id"]]["reason"], status[ghost["id"]]["reason"])   # 있는지 없는지 구분되지 않는다
        self.assertEqual([r[0] for r in self.owner.execute("SELECT id FROM peer_action")], [ok["id"]])
        base = sent[0]
        for bad in ("x", [1], [{**base, "extra": 1}], [{k: v for k, v in base.items() if k != "actor"}],
                    [{**base, "id": "../x"}], [{**base, "base_revision": True}], [{**base, "base_req_ver": 0}],
                    [{**base, "data": []}], [{**base, "actor": "x" * 200}], [base, base],
                    [{**base, "id": f"{i:08d}-0000-4000-8000-000000000000"} for i in range(self.pa.MAX_COMMANDS + 1)]):
            with self.subTest(bad=str(bad)[:40]), self.assertRaises(ValueError):
                with core.tx(self.owner):
                    self.pa.handle_incoming(self.owner, REQUESTER, A, bad)
        for scope in ("", None, "x" * 30):
            with self.assertRaises(ValueError):
                self.pa.handle_incoming(self.owner, REQUESTER, scope, [])
        self.assertEqual(self.owner.execute("SELECT count(*) FROM peer_action").fetchone()[0], 1)
        for bad in ("x", [{"id": ok["id"]}], [{"id": ok["id"], "status": "DONE", "reason": "", "at": None}]):
            with self.assertRaises(ValueError):
                self.pa.accept_replies(self.req, OWNER, bad)
        self.assertEqual(self.outgoing(ok["id"])["status"], "PENDING")

    def test_wire_and_tables_hold_only_business_fields(self):
        rid = self.request()
        self.mirror()
        for bad in ({"planned_date": NEXT, "code": "RESIDENT", "text": "", "phone": "01000000001"},
                    {"planned_date": "내일", "code": "RESIDENT"}, {"planned_date": NEXT, "code": "ALIEN"},
                    {"planned_date": NEXT, "code": "OTHER", "text": ""}, "x", None):
            with self.subTest(bad=bad), self.assertRaises(core.UserError):
                self.queue(rid, "SCHEDULE", bad)
        with self.assertRaises(core.UserError):
            self.queue(rid, "DROP TABLE", {})
        with self.assertRaises(core.UserError):
            self.queue(rid, "SCHEDULE", {"planned_date": DAY, "code": "RESIDENT", "text": ""})   # 지금과 같은 날짜
        with self.assertRaises(core.UserError):
            self.queue("fixture-missing")
        self.queue(rid)
        sent, replies = self.exchange()
        stored = [json.dumps(list(r), ensure_ascii=False, default=str) for con in (self.owner, self.req)
                  for r in con.execute("SELECT * FROM peer_action")]
        logged = [json.dumps(list(r), ensure_ascii=False, default=str) for con in (self.owner, self.req)
                  for r in con.execute("SELECT * FROM audit_log WHERE entity='peer_action'")]
        self.assertTrue(logged)
        text = json.dumps([sent, replies, stored, logged, self.pa.list_actions(self.owner), self.pa.list_actions(self.req)], ensure_ascii=False)
        for secret in PRIVATE:
            self.assertNotIn(secret, text)
        self.assertNotIn("가상 일정 요청", json.dumps(logged, ensure_ascii=False))   # 사유 글은 변경 이력 본문에 남기지 않는다

    # ------------------------------------------------------------ 권한
    def test_roles_and_assigned_dongs_are_checked_from_the_database(self):
        rid = self.request()
        self.mirror()
        for actor in (self.clerk_b, {"user_id": "fixture-nobody", "username": "x", "role": "ADMIN"}, {}, None,
                      {**self.clerk_b, "role": "ADMIN"}):   # 세션에 적힌 역할이 아니라 DB의 계정을 본다
            with self.subTest(actor=actor), self.assertRaises(core.UserError):
                self.queue(rid, actor=actor)
        queued = self.queue(rid)
        self.exchange()
        for user in (self.lead, self.dong_b, {**self.dong_b, "role": "ADMIN"}, {}):
            with self.subTest(user=user), self.assertRaises(core.UserError):
                self.pa.decide(self.owner, queued["id"], user, True, "")
        with self.assertRaises(core.UserError):
            self.pa.decide(self.owner, queued["id"], self.lead, False, "가상 반려")
        self.assertEqual(self.incoming(queued["id"])["status"], "PENDING")
        users.set_user_dongs(self.owner, self.dong_a["user_id"], [core.one(self.owner, "SELECT id FROM dong WHERE name=?", (B,))["id"]])
        with self.assertRaises(core.UserError):   # 담당 동이 바뀐 뒤의 오래된 세션
            self.pa.decide(self.owner, queued["id"], self.dong_a, True, "")
        users.set_user_dongs(self.owner, self.dong_a["user_id"], [core.one(self.owner, "SELECT id FROM dong WHERE name=?", (A,))["id"]])
        users.set_user_active(self.owner, self.intake_user["user_id"], False, "fixture-system")
        with self.assertRaises(core.UserError):
            self.pa.decide(self.owner, queued["id"], self.intake_user, True, "")
        self.as_actor(self.dong_a)
        self.assertEqual(self.pa.decide(self.owner, queued["id"], self.dong_a, True, "")["status"], "APPROVED")
        self.assertEqual([x["id"] for x in self.pa.list_actions(self.owner, dong=A)], [queued["id"]])
        self.assertEqual(self.pa.list_actions(self.owner, dong=B), [])
        self.assertEqual(self.pa.list_actions(self.req, dong=B), [])

        self.partner(self.owner, REQUESTER, "*")
        rid = self.request("이관할 수거 정정")
        self.records.clear_peer(self.req, OWNER)
        self.mirror("*")
        move = self.queue(rid, "COLLECTION_FIX", {"note": "합성 이전 관할 요청"})
        self.exchange(scope="*")
        intake.set_requests_dong(self.owner, [rid], B, "합성 이관")
        with self.assertRaises(core.UserError):
            self.pa.decide(self.owner, move["id"], self.dong_b, True, "")
        self.assertEqual(self.pa.decide(self.owner, move["id"], self.admin, True, "")["status"], "APPROVED")

    def test_sender_must_still_be_entitled_when_the_owner_decides(self):
        ids = [self.request(str(i)) for i in range(4)]
        self.mirror()
        queued = [self.queue(rid) for rid in ids]
        self.exchange()
        self.partner(self.owner, REQUESTER, B)   # 허용 동이 바뀜
        with self.assertRaises(core.UserError):
            self.pa.decide(self.owner, queued[0]["id"], self.intake_user, True, "")
        self.assertEqual(self.pa.decide(self.owner, queued[0]["id"], self.intake_user, False, "가상 권한 변경")["status"], "REJECTED")
        self.partner(self.owner, REQUESTER, A)
        self.owner.execute("UPDATE peer_local SET enabled=0")   # 이 PC의 동기화 중지
        with self.assertRaises(core.UserError):
            self.pa.decide(self.owner, queued[1]["id"], self.intake_user, True, "")
        self.owner.execute("UPDATE peer_local SET enabled=1")
        self.owner.execute("DELETE FROM peer_partner WHERE node_id=?", (REQUESTER,))   # 상대 승인 해제
        with self.assertRaises(core.UserError):
            self.pa.decide(self.owner, queued[2]["id"], self.intake_user, True, "")
        self.partner(self.owner, REQUESTER, A)
        self.assertEqual({self.source(rid)["planned_date"] for rid in ids}, {DAY})
        self.assertEqual(self.pa.decide(self.owner, queued[3]["id"], self.intake_user, True, "")["status"], "APPROVED")

    # ------------------------------------------------------------ 수납·환불·정정 요청
    def test_payment_and_refund_go_through_existing_functions_with_work_roles(self):
        rid = self.request()
        self.mirror()
        price = self.fee["price"] * 2
        pay = self.queue(rid, "PAYMENT", {"amount": price, "method": "현장 현금", "paid_on": DAY, "receipt_ref": "가상-1"})
        self.exchange()
        with self.assertRaises(core.UserError):   # 수납은 접수 담당·관리자만 (동 담당·팀장 불가)
            self.pa.decide(self.owner, pay["id"], self.dong_a, True, "")
        self.assertEqual(self.owner.execute("SELECT count(*) FROM payment").fetchone()[0], 0)
        self.as_actor(self.intake_user)
        self.assertEqual(self.pa.decide(self.owner, pay["id"], self.intake_user, True, "")["status"], "APPROVED")
        rows = core.rows(self.owner, "SELECT kind,amount,method,paid_on,receipt_ref,source FROM payment WHERE request_id=?", (rid,))
        self.assertEqual(rows, [{"kind": "PAY", "amount": price, "method": "현장 현금", "paid_on": DAY, "receipt_ref": "가상-1", "source": "수기"}])
        self.exchange()
        self.assertEqual(self.records.get_received(self.req, OWNER, rid)["paid_total"], price)

        with self.assertRaises(core.UserError):   # 요청 PC가 본 납부액보다 큰 환불
            self.queue(rid, "REFUND", {"amount": price + 1, "note": "가상 환불"})
        refund = self.queue(rid, "REFUND", {"amount": price, "note": "가상 환불 요청"})
        self.exchange()
        self.assertEqual(self.pa.decide(self.owner, refund["id"], self.intake_user, True, "")["status"], "APPROVED")
        case = core.one(self.owner, "SELECT status,amount,requested_by,cause FROM refund_case WHERE request_id=?", (rid,))
        self.assertEqual(case, {"status": "REQUESTED", "amount": price, "requested_by": "owner_intake", "cause": "MANUAL"})
        self.assertEqual(self.owner.execute("SELECT count(*) FROM payment WHERE kind='REFUND'").fetchone()[0], 0)  # 결재·지급은 기존 화면에서

    def test_business_error_on_approval_leaves_the_request_waiting(self):
        rid = self.request()
        self.mirror()
        move = self.queue(rid, "DONG", {"dong": "가상없는동", "reason": "가상 이관"})
        self.exchange()
        with self.assertRaises(core.UserError):
            self.pa.decide(self.owner, move["id"], self.admin, True, "")
        self.assertEqual((self.incoming(move["id"])["status"], self.source(rid)["dong"]), ("PENDING", A))
        self.assertEqual(self.pa.decide(self.owner, move["id"], self.admin, False, "가상 미등록 동")["status"], "REJECTED")

    def test_correction_requests_are_notes_handled_on_normal_screens(self):
        rid = self.request()
        self.mirror()
        ids = [self.queue(rid, kind, {"note": "가상 정정 요청 " + kind})["id"]
               for kind in ("DISPATCH_FIX", "COLLECTION_FIX", "PAYMENT_FIX", "REFUND_FIX")]
        with self.assertRaises(core.UserError):
            self.queue(self.request("둘"), "DISPATCH_FIX", {"note": " "})
        self.exchange()
        before = dict(self.source(rid))
        intake.reschedule_requests(self.owner, [rid], NEXT, "OTHER", "가상 정상 경로 처리")   # 담당자가 기존 화면에서 직접 처리
        done = self.pa.decide(self.owner, ids[0], self.dong_a, True, "가상 처리 완료")
        self.assertEqual((done["status"], done["applied"], done["manual"]), ("APPROVED", False, True))
        with self.assertRaises(core.UserError):   # 수납 정정 확인은 접수 담당·관리자만
            self.pa.decide(self.owner, ids[2], self.dong_a, True, "")
        for action_id in ids[1:]:
            self.assertEqual(self.pa.decide(self.owner, action_id, self.admin, True, "")["applied"], False)
        after = self.source(rid)
        self.assertEqual((after["req_ver"], after["status"]), (before["req_ver"] + 1, before["status"]))
        self.assertEqual(self.owner.execute("SELECT count(*) FROM payment").fetchone()[0], 0)
        self.assertEqual(self.owner.execute("SELECT count(*) FROM refund_case").fetchone()[0], 0)

    # ------------------------------------------------------------ 권한 회수·범위 변경
    def test_revocation_and_narrowed_grant_stop_old_requests(self):
        keep, lost = self.request(), self.request("별동", B)
        self.mirror("*")
        kept = self.queue(keep)
        dropped = self.queue(lost, actor=self.req_admin)
        # 원본 PC가 허용 범위를 줄여 사본이 다시 채워진 상태: 범위를 벗어난 예전 신청은 보내지도 보여 주지도 않는다
        self.records.clear_peer(self.req, OWNER)
        self.assertEqual(self.pa.outbound(self.req, OWNER), [])
        self.assertEqual(self.pa.list_actions(self.req), [])
        self.pa.accept_replies(self.req, OWNER, [])  # 아직 새 범위를 받기 전이므로 범위 안에 남을 요청을 보존한다.
        self.assertEqual(self.req.execute("SELECT count(*) FROM peer_action").fetchone()[0], 2)
        self.mirror(A)
        self.assertEqual([c["id"] for c in self.pa.outbound(self.req, OWNER)], [kept["id"]])
        self.assertEqual([x["id"] for x in self.pa.list_actions(self.req)], [kept["id"]])
        with core.tx(self.req):
            self.pa.accept_replies(self.req, OWNER, [])   # 새 범위에서 빠진 동은 끝 묶음 전에도 지운다.
        self.assertEqual(self.req.execute("SELECT count(*) FROM peer_action").fetchone()[0], 1)
        with core.tx(self.req):
            self.pa.accept_replies(self.req, OWNER, [], complete=True)
        self.assertEqual([r[0] for r in self.req.execute("SELECT id FROM peer_action")], [kept["id"]])
        self.assertNotIn(dropped["id"], json.dumps(self.pa.list_actions(self.req)))

        self.exchange()
        self.assertEqual(self.owner.execute("SELECT count(*) FROM peer_action").fetchone()[0], 1)
        with self.assertRaises(RuntimeError), core.tx(self.owner):
            self.pa.clear_peer(self.owner, REQUESTER)
            raise RuntimeError("가상 롤백")
        self.assertEqual(self.owner.execute("SELECT count(*) FROM peer_action").fetchone()[0], 1)
        self.pa.clear_peer(self.owner, REQUESTER)
        self.pa.clear_peer(self.req, OWNER)
        self.pa.clear_peer(self.req, "fixture-unknown")
        for con in (self.owner, self.req):
            self.assertEqual(con.execute("SELECT count(*) FROM peer_action").fetchone()[0], 0)
        with self.assertRaises(core.UserError):
            self.pa.decide(self.owner, kept["id"], self.intake_user, True, "")
        self.assertEqual(self.source(keep)["planned_date"], DAY)

    def test_queue_needs_an_approved_running_partner(self):
        rid = self.request()
        self.mirror()
        self.req.execute("UPDATE peer_local SET enabled=0")
        with self.assertRaises(core.UserError):
            self.queue(rid)
        self.req.execute("UPDATE peer_local SET enabled=1")
        self.req.execute("DELETE FROM peer_partner")
        with self.assertRaises(core.UserError):
            self.queue(rid)
        self.assertEqual(self.req.execute("SELECT count(*) FROM peer_action").fetchone()[0], 0)

    def test_private_decision_is_rechecked_at_repeat_and_release(self):
        rid = self.request()
        self.mirror()
        action = self.queue(rid)
        sent, _ = self.exchange()
        self.pa.decide(self.owner, action["id"], self.intake_user, False, "합성 비공개 결정")
        _, notes = self.exchange(commands=sent)
        self.assertEqual(notes[0]["reason"], "합성 비공개 결정")
        intake.set_requests_dong(self.owner, [rid], B, "합성 업무 이관")
        replay = self.pa.handle_incoming(self.owner, REQUESTER, A, sent)
        self.assertNotIn("합성 비공개", json.dumps(replay, ensure_ascii=False))
        self.assertFalse(self.pa.can_release_replies(self.owner, REQUESTER, A, notes))
        self.assertTrue(self.pa.can_release_replies(self.owner, REQUESTER, A, replay))
        self.assertEqual(self.pa.list_actions(self.owner, dong=A), [])
        self.assertEqual(self.pa.list_actions(self.owner, dong=B), [])
        self.partner(self.owner, REQUESTER, "*")
        other_scope = self.pa.handle_incoming(self.owner, REQUESTER, B, sent)
        self.assertNotIn("합성 비공개", json.dumps(other_scope, ensure_ascii=False))
        self.assertFalse(self.pa.can_release_replies(self.owner, REQUESTER, B, notes))
        self.assertTrue(self.pa.can_release_replies(self.owner, REQUESTER, B, other_scope))
        batch = self.records.export_changes(self.owner, REQUESTER, A, self.records.received_cursor(self.req, OWNER))
        self.records.apply_changes(self.req, OWNER, A, batch)
        self.pa.accept_replies(self.req, OWNER, replay, complete=False, changes=batch["changes"])
        self.assertEqual(self.req.execute("SELECT COUNT(*) FROM peer_action WHERE id=?", (action["id"],)).fetchone()[0], 0)

    def test_purging_origin_erases_action_text_and_deduplicates_after_reapproval(self):
        rid = self.request()
        self.mirror()
        action = self.queue(rid, "PAYMENT", {"amount": 1000, "method": "현장 현금", "receipt_ref":"합성 비밀 영수증"})
        sent, _ = self.exchange()
        self.pa.decide(self.owner, action["id"], self.intake_user, True, "합성 비밀 결정")
        _, receipt = self.exchange(commands=sent)
        with core.tx(self.owner):
            privacy.pseudonymize(self.owner, rid, core.now())
        for sql in ("SELECT * FROM peer_action", "SELECT note FROM audit_note"):
            self.assertNotIn("합성 비밀", str(self.owner.execute(sql).fetchall()))
        self.assertFalse(self.pa.can_release_replies(self.owner, REQUESTER, A, receipt))
        replies = self.pa.handle_incoming(self.owner, REQUESTER, A, sent)
        self.assertNotIn("합성 비밀", json.dumps(replies, ensure_ascii=False))
        self.assertTrue(self.pa.can_release_replies(self.owner, REQUESTER, A, replies))
        self.mirror()
        self.assertFalse(self.req.execute("SELECT 1 FROM peer_action WHERE id=?", (action["id"],)).fetchone())
        self.assertEqual(self.owner.execute("SELECT count(*) FROM payment WHERE request_id=?", (rid,)).fetchone()[0], 1)

        current = self.request("다른 수납")
        self.mirror()
        pay = self.queue(current, "PAYMENT", {"amount": 1000, "method":"현장 현금"})
        packet, _ = self.exchange()
        self.pa.decide(self.owner, pay["id"], self.intake_user, True, "합성 비밀 처리")
        self.pa.clear_peer(self.owner, REQUESTER)
        after = self.pa.handle_incoming(self.owner, REQUESTER, A, packet)
        self.assertEqual(after[0]["status"], "APPROVED")
        self.assertNotIn("합성 비밀", json.dumps(after, ensure_ascii=False))
        self.assertFalse(self.owner.execute("SELECT 1 FROM peer_action WHERE id=?", (pay["id"],)).fetchone())
        with self.assertRaises(core.UserError):
            self.pa.decide(self.owner, pay["id"], self.intake_user, True, "")
        self.assertEqual(self.owner.execute("SELECT count(*) FROM payment WHERE request_id=?", (current,)).fetchone()[0], 1)

    def test_duplicate_sources_block_queue_and_financial_decision(self):
        rid = self.request()
        batch = self.records.export_changes(self.owner, REQUESTER, A, 0)
        self.mirror()
        action = self.queue(rid, "PAYMENT", {"amount": 1000, "method":"현장 현금"})
        self.exchange()
        self.assertIs(self.incoming(action["id"])["origin_conflict"], False)
        self.assertIs(self.outgoing(action["id"])["origin_conflict"], False)
        self.records.apply_changes(self.req, OTHER, A, batch)
        self.records.apply_changes(self.owner, OTHER, A, batch)
        self.assertTrue(self.records.duplicate_sources(self.req, rid))
        self.assertTrue(self.records.duplicate_sources(self.owner, rid))
        self.assertIs(self.incoming(action["id"])["origin_conflict"], True)
        self.assertIs(self.outgoing(action["id"])["origin_conflict"], True)
        self.assertNotIn(OTHER, json.dumps(self.incoming(action["id"]), ensure_ascii=False))
        sent = self.pa.outbound(self.req, OWNER)
        self.assertEqual(sent, [])
        with self.assertRaises(core.UserError):
            self.queue(rid, "DISPATCH_FIX", {"note":"합성 요청"})
        with self.assertRaises(core.UserError):
            self.pa.decide(self.owner, action["id"], self.intake_user, True, "")
        self.assertEqual(self.owner.execute("SELECT count(*) FROM payment WHERE request_id=?", (rid,)).fetchone()[0], 0)
        self.records.clear_peer(self.req, OTHER)
        self.assertIs(self.outgoing(action["id"])["origin_conflict"], False)
        packet = self.pa.outbound(self.req, OWNER)[0]
        other_id = "fixture-second-action"
        rejected = self.pa.handle_incoming(self.owner, REQUESTER, A, [{**packet, "id": other_id}])
        self.assertEqual(rejected[0]["status"], "REJECTED")
        self.assertTrue(self.pa.can_release_replies(self.owner, REQUESTER, A, rejected))
        self.assertIsNone(self.owner.execute("SELECT 1 FROM peer_action WHERE id=?", (other_id,)).fetchone())
        self.records.clear_peer(self.owner, OTHER)
        self.assertIs(self.incoming(action["id"])["origin_conflict"], False)

    def test_new_received_scope_scrubs_old_note_even_if_same_id_is_visible(self):
        rid = self.request()
        self.mirror("*")
        action = self.queue(rid, "DISPATCH_FIX", {"note": "합성 이전 동 요청"})
        intake.set_requests_dong(self.owner, [rid], B, "합성 업무 이관")
        self.records.clear_peer(self.req, OWNER)
        self.mirror(B)
        self.assertEqual(self.records.get_received(self.req, OWNER, rid)["dong"], B)
        self.assertEqual(self.pa.outbound(self.req, OWNER), [])
        self.assertEqual(self.pa.list_actions(self.req), [])
        self.pa.accept_replies(self.req, OWNER, [], complete=True)
        self.assertIsNone(self.req.execute("SELECT 1 FROM peer_action WHERE id=?", (action["id"],)).fetchone())

    def test_unresolved_first_page_does_not_hide_later_decisions(self):
        ids = [self.request(str(i)) for i in range(51)]
        self.mirror()
        self.mirror()
        with patch.object(self.pa, "now", return_value="2098-01-01T00:00:00Z"):
            initial = {self.queue(rid)["id"] for rid in ids[:50]}
            first, _ = self.exchange()
            self.assertEqual({c["id"] for c in first}, initial)
        with patch.object(self.pa, "now", return_value="2098-01-02T00:00:00Z"):
            last = self.queue(ids[50])["id"]
        prepared = self.pa.outbound(self.req, OWNER)
        self.assertEqual(prepared, self.pa.outbound(self.req, OWNER))
        self.assertEqual(prepared[0]["id"], last)
        self.exchange()
        self.pa.decide(self.owner, last, self.admin, False, "합성 51번째 결정")
        polled = []
        for _ in range(3):
            page, _ = self.exchange()
            polled.extend(c["id"] for c in page)
        self.assertEqual(set(polled), initial | {last})
        self.assertEqual(self.outgoing(last)["reason"], "합성 51번째 결정")

    def test_incoming_approval_precedes_300_newer_final_entries(self):
        rid = self.request()
        self.mirror()
        open_id = self.queue(rid)["id"]
        self.exchange()
        with core.tx(self.owner):
            self.owner.executemany("""INSERT INTO peer_action(direction,peer_id,id,request_id,dong,scope,action,
                data_json,digest,base_revision,base_req_ver,actor,status,created_at,updated_at)
                SELECT direction,peer_id,?,request_id,dong,scope,action,data_json,digest,base_revision,base_req_ver,actor,
                       'REJECTED',created_at,'2099-01-01T00:00:00Z' FROM peer_action WHERE id=?""",
                                   [(f"fixture-final-{i}", open_id) for i in range(300)])
        listed = self.pa.list_actions(self.owner)
        self.assertEqual(len(listed), 300)
        self.assertEqual(listed[0]["id"], open_id)

    def test_retention_due_record_hides_its_note_before_scheduled_purge(self):
        rid = self.request()
        self.mirror()
        item = self.queue(rid, "COLLECTION_FIX", {"note": "합성 파기 예정 글"})
        sent, _ = self.exchange()
        self.pa.decide(self.owner, item["id"], self.admin, False, "합성 파기 예정 결정")
        notes = self.pa.handle_incoming(self.owner, REQUESTER, A, sent)
        self.owner.execute("UPDATE request SET status='CANCELLED',cancelled_at='1999-01-01T01:00:00Z' WHERE id=?", (rid,))
        self.assertTrue(privacy.purge_candidates(self.owner, ids=[rid]))
        self.assertFalse(self.pa.can_release_replies(self.owner, REQUESTER, A, notes))
        self.assertEqual(self.pa.list_actions(self.owner, dong=A), [])
        self.assertEqual(self.pa.handle_incoming(self.owner, REQUESTER, A, sent)[0]["reason"], "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
