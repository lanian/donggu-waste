"""동별 PC 사이의 접수 변경 전달. 두 임시 SQLCipher DB와 가상 접수만 사용한다."""
import copy
from concurrent.futures import ThreadPoolExecutor
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "pc"))
from dgpc import area, core, intake, payments, privacy, results, service, store, users


A, B = "가상솔동", "가상별동"
SENDER, RECEIVER = "fixture-owner", "fixture-recipient"
DAY = "2026-12-07"
LOW, HIGH = "1" * 64, "e" * 64


class PeerRecordTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec("dgpc.peer_records"), "동별 접수 전송 저장소가 필요합니다.")
        from dgpc import peer_records
        self.peer = peer_records
        temp = self.enterContext(tempfile.TemporaryDirectory(prefix="dg-peer-records-"))
        self.root = Path(temp)
        self.enterContext(patch.dict(os.environ, {"DG_DB_KEY": "peer-records-synthetic-only", "DG_STATE": temp}))
        self.owner = self.database("owner")
        self.receiver = self.database("receiver")
        self.dong_id = area.save_dong(self.owner, {"name": A, "code": "A1"})
        area.save_dong(self.owner, {"name": B, "code": "B2"})
        self.fee = next(x for x in service.FEE_ROWS.values() if x["status"] == "CONFIRMED" and x["price"] > 0)

    def database(self, name, *, create=True, readonly=False):
        with patch.dict(os.environ, {"DG_STATE": str(self.root / name)}):
            con = store.connect(create=create, readonly=readonly)
        self.addCleanup(con.close)
        return con

    def request(self, suffix="솔", dong=A, con=None):
        return intake.create_request(con or self.owner, {
            "name": "가상주민" + suffix, "phone": "01000000001", "address": "가상도로 " + suffix,
            "dong": dong, "memo": "공유 제외 사무실 메모", "planned_date": DAY,
            "items": [{"fee_rate_id": self.fee["id"], "qty": 3}],
        })["id"]

    def export(self, scope=A, after=0, **kwargs):
        return self.peer.export_changes(self.owner, RECEIVER, scope, after, **kwargs)

    def sync(self, scope=A, sender=SENDER):
        after = self.peer.received_cursor(self.receiver, sender)
        batch = self.export(scope, after)
        self.assertEqual(self.peer.apply_changes(self.receiver, sender, scope, batch), batch["upto"])
        return batch

    def field_copy(self, con, rid, dong=A):
        with core.tx(con):
            results._field_request(con, rid, {"name": "가상 휴대폰 원본", "phone": "01000000001",
                "address": "가상도로 솔", "dong": dong, "planned_date": DAY,
                "items": [{"fee_rate_id": self.fee["id"], "qty": 3}]}, "fixture-phone")

    def approved(self, con, own, peer):
        con.execute("""INSERT INTO peer_local(id,enabled,node_id,cert_pem,key_pem,label,scope,host,port)
            VALUES(1,1,?,'fixture','fixture','가상 시험 PC','*','127.0.0.1',8876)""", (own,))
        con.execute("""INSERT INTO peer_partner(node_id,cert_pem,issuer,label,host,port,scope,grant_epoch,received_epoch,last_ok,state)
            VALUES(?,'fixture','fixture','가상 상대','127.0.0.1',8877,'*','fixture','fixture',?,'OK')""", (peer, core.now()))
        users.create_user(con, "fixture-admin", "가상 관리자", "ADMIN", "fixture-password-test-123")

    def test_duplicate_identity_is_date_and_access_scoped_and_ignores_printed_number(self):
        self.assertTrue(callable(getattr(self.peer, "duplicate_sources", None)), "원본 중복 확인이 필요합니다.")
        rid = self.request()
        first = self.sync("*", LOW)
        area.save_dong(self.receiver, {"name": A})
        independent = self.request(con=self.receiver)
        self.assertNotEqual(independent, rid)
        self.assertEqual(intake.get_request(self.receiver, independent)["receipt_no"], first["changes"][0]["record"]["receipt_no"])
        self.assertEqual(self.peer.duplicate_sources(self.receiver, rid), [])
        self.assertEqual(self.peer.duplicate_count_for_date(self.receiver, DAY), 0)
        second = copy.deepcopy(first)
        second["changes"][0]["record"].update(dong=B, planned_date="2026-12-08")
        self.peer.apply_changes(self.receiver, HIGH, "*", second)
        self.assertEqual(self.peer.duplicate_sources(self.receiver, rid), [LOW, HIGH])
        self.assertEqual(self.peer.duplicate_count_for_date(self.receiver, DAY), 1)
        self.assertEqual(self.peer.duplicate_count_for_date(self.receiver, "2026-12-08"), 1)
        self.assertEqual(self.peer.duplicate_count_for_date(self.receiver, DAY, allowed_dongs=[A]), 0)
        self.assertEqual(self.peer.duplicate_sources(self.receiver, rid, allowed_peers=[LOW]), [])
        self.assertTrue(all(r["origin_conflict"] for r in self.peer.list_received(self.receiver)))
        scoped = self.peer.list_received(self.receiver, allowed_dongs=[A])
        self.assertEqual([(r["peer_id"],r["origin_conflict"]) for r in scoped], [(LOW, False)])
        self.assertFalse(self.peer.get_received(self.receiver, LOW, rid, allowed_peers=[LOW])["origin_conflict"])
        with self.assertRaises(KeyError):
            self.peer.get_received(self.receiver, HIGH, rid, allowed_dongs=[A])
        self.field_copy(self.receiver, rid)
        self.assertEqual(self.peer.duplicate_sources(self.receiver, rid, allowed_dongs=[A]), ["local", LOW])
        self.assertEqual(self.peer.duplicate_sources(self.receiver, rid), ["local", LOW, HIGH])
        self.assertFalse(self.peer.get_received(self.receiver, HIGH, rid, allowed_dongs=[B])["origin_conflict"])
        self.assertNotIn("origin_conflict", self.export("*")["changes"][0]["record"])

    def test_duplicate_checks_seek_the_request_id_in_each_source_for_a_paged_list(self):
        query = """SELECT candidate.rid FROM peer_record_received candidate WHERE """ + self.peer._conflict("candidate.rid", {}) + """
            ORDER BY candidate.received_at DESC,candidate.peer_id,candidate.rid LIMIT 201"""
        plan = [r[3] for r in self.receiver.execute("EXPLAIN QUERY PLAN " + query)]
        self.assertTrue(any("ix_peer_record_received_rid (rid=?)" in step for step in plan), plan)
        self.assertTrue(any("ix_peer_record_received_order" in step for step in plan), plan)
        self.assertTrue(any("sqlite_autoindex_request_1 (id=?)" in step for step in plan), plan)

    def test_only_higher_node_can_retire_a_cancelled_copy_and_real_edits_reopen_it(self):
        self.assertTrue(callable(getattr(self.peer, "retire_duplicate", None)), "원본 PC의 명시적인 중복 정리가 필요합니다.")
        self.approved(self.owner, LOW, HIGH)
        self.approved(self.receiver, HIGH, LOW)
        area.save_dong(self.receiver, {"name": A})
        rid = self.request()
        self.field_copy(self.receiver, rid)
        for con in (self.owner, self.receiver):
            intake.cancel_request(con, rid, "가상 중복 확인", code="OTHER")
        low_batch = self.peer.export_changes(self.owner, HIGH, "*", 0)
        high_batch = self.peer.export_changes(self.receiver, LOW, "*", 0)
        self.peer.apply_changes(self.receiver, LOW, "*", low_batch)
        self.peer.apply_changes(self.owner, HIGH, "*", high_batch)
        self.assertFalse(self.peer.retirement_status(self.owner, rid)["eligible"])
        self.assertEqual(self.peer.retirement_status(self.receiver, rid)["keep_peer"], LOW)
        with self.assertRaises(core.UserError):
            self.peer.retire_duplicate(self.receiver, rid, LOW, "무권한 시험")
        def attempt(con, keep):
            token = core.ACTOR.set("fixture-admin")
            try:
                return self.peer.retire_duplicate(con, rid, keep, "가상 내부 확인 사유")
            finally:
                core.ACTOR.reset(token)
        with ThreadPoolExecutor(2) as pool:
            low = pool.submit(attempt, self.owner, HIGH)
            high = pool.submit(attempt, self.receiver, LOW)
            with self.assertRaises(core.UserError):
                low.result(timeout=8)
            self.assertTrue(high.result(timeout=8)["retired"])
        self.assertTrue(attempt(self.receiver, LOW)["retired"])
        self.assertEqual(self.receiver.execute("SELECT COUNT(*) FROM peer_record_retired WHERE rid=?", (rid,)).fetchone()[0], 1)
        self.assertEqual(intake.get_request(self.receiver, rid)["status"], "CANCELLED")
        self.assertEqual(self.peer.duplicate_count_for_date(self.receiver, DAY), 0)
        self.assertEqual(self.peer.duplicate_sources(self.receiver, rid), [])
        log = core.rows(self.receiver, "SELECT detail FROM audit_log WHERE action='RETIRE_DUPLICATE' AND entity_id=?", (rid,))
        self.assertEqual(len(log), 1)
        self.assertNotIn("내부 확인", log[0]["detail"])
        self.assertEqual(self.receiver.execute("SELECT count(*) FROM audit_note WHERE request_id=? AND note='가상 내부 확인 사유'",(rid,)).fetchone()[0], 1)
        tomb = self.peer.export_changes(self.receiver, LOW, "*", high_batch["upto"])
        self.assertEqual(tomb["changes"], [{"id": rid, "op": "delete", "seq": tomb["upto"]}])
        self.peer.apply_changes(self.owner, HIGH, "*", tomb)
        self.assertEqual(self.peer.duplicate_sources(self.owner, rid), [])
        self.assertEqual(self.peer.export_changes(self.receiver, LOW, A, 0)["changes"][0]["op"], "delete")
        self.receiver.execute("UPDATE request SET paid_total=paid_total WHERE id=?", (rid,))
        self.assertTrue(self.peer.retirement_status(self.receiver, rid)["retired"])
        self.receiver.execute("UPDATE request SET name='가상 원본 재정정' WHERE id=?", (rid,))
        self.assertFalse(self.peer.retirement_status(self.receiver, rid)["retired"])
        self.assertEqual(self.peer.duplicate_count_for_date(self.receiver, DAY), 1)
        again = self.peer.export_changes(self.receiver, LOW, "*", tomb["upto"])
        self.assertEqual(again["changes"][0]["record"]["name"], "가상 원본 재정정")

    def test_retiring_checks_actual_money_refund_collection_and_fresh_approval(self):
        self.assertTrue(callable(getattr(self.peer, "retirement_status", None)), "중복 원본의 정리 근거가 필요합니다.")
        self.approved(self.owner, HIGH, LOW)
        rid = self.request()
        self.peer.apply_changes(self.owner, LOW, "*", self.export("*"))
        actor = core.ACTOR.set("fixture-admin")
        self.addCleanup(core.ACTOR.reset, actor)
        with self.assertRaises(core.UserError):
            self.peer.retire_duplicate(self.owner, rid, LOW, "가상 확인")
        intake.cancel_request(self.owner, rid, "가상 취소")
        with self.assertRaises(core.UserError):
            self.peer.retire_duplicate(self.owner, rid, LOW, " ")
        self.assertTrue(self.peer.retirement_status(self.owner, rid)["eligible"])
        for guard in (
            "INSERT INTO payment(id,request_id,kind,amount,method,paid_on,recorded_at) VALUES('p',?,'PAY',100,'현금','2026-12-07','2026-12-07')",
            "INSERT INTO refund_case(id,request_id,cause,amount,status,created_at) VALUES('f',?,'OTHER',10,'REQUESTED','2026-12-07')",
            """INSERT INTO result_event(event_id,import_id,device_id,device_seq,request_id,assign_ver,kind,body_json,apply_status)
               VALUES('e','fixture-mark','fixture',1,?,1,'ITEM_RESULT','{"qty_collected":1}','APPLIED')""",
            "UPDATE peer_partner SET last_ok='2020-01-01T00:00:00Z' WHERE node_id=?",
        ):
            self.owner.execute("SAVEPOINT guard_fixture")
            try:
                self.owner.execute("""INSERT INTO result_import(id,channel,device_id,package_sha256,imported_at)
                                      VALUES('fixture-mark','USB','fixture','fixture','2026-12-07')""")
                self.owner.execute(guard, (LOW if "peer_partner" in guard else rid,))
                self.assertFalse(self.peer.retirement_status(self.owner, rid)["eligible"])
                with self.assertRaises(core.UserError):
                    self.peer.retire_duplicate(self.owner, rid, LOW, "가상 근거")
            finally:
                self.owner.execute("ROLLBACK TO guard_fixture")
                self.owner.execute("RELEASE guard_fixture")
        self.assertEqual(self.owner.execute("SELECT COUNT(*) FROM peer_record_retired").fetchone()[0], 0)

    def test_party_scope_and_business_fields_only(self):
        rid = self.request()
        other = self.request("별동비공개", B)
        unassigned = self.request("미배정비공개", "")
        intake.add_contact(self.owner, rid, {"kind": "문의", "content": "공유 제외 통화내용"})
        self.owner.execute("INSERT INTO pc_key VALUES ('fixture-secret', ?, ?)", (b"private-key-fixture", core.now()))
        batch = self.sync()
        self.assertEqual(set(batch), {"after", "upto", "changes", "more"})
        self.assertFalse(batch["more"])
        self.assertEqual([c["id"] for c in batch["changes"]], [rid])
        self.assertEqual({x["id"] for x in self.export("*")["changes"]}, {rid, other, unassigned})
        encoded = json.dumps(batch, ensure_ascii=False)
        for secret in (other, unassigned, "별동비공개", "미배정비공개", "공유 제외", "private-key-fixture",
                       "contacts", "origin_device", "body_json", "snapshot_json", "reduction_proof", "photo"):
            self.assertNotIn(secret, encoded)
        detail = self.peer.get_received(self.receiver, SENDER, rid)
        self.assertEqual((detail["id"], detail["peer_id"], detail["dong_id"], detail["dong_code"],
                          detail["name"], detail["phone"]), (rid, SENDER, self.dong_id, "A1", "가상주민솔", "01000000001"))
        self.assertEqual((detail["items"][0]["name"], detail["items"][0]["qty_received"], detail["fee_final"]),
                         (self.fee["name"], 3, self.fee["price"] * 3))
        self.assertEqual([x["id"] for x in self.peer.list_received(self.receiver, dong=A, q="가상도로")], [rid])
        self.assertEqual(self.peer.list_received(self.receiver, dong=B), [])
        self.assertEqual(self.peer.list_received(self.receiver, q="%"), [])
        self.assertNotIn("items", self.peer.list_received(self.receiver)[0])
        self.assertEqual(self.receiver.execute("SELECT count(*) FROM request").fetchone()[0], 0)
        self.assertEqual(self.peer.export_changes(self.receiver, SENDER, "*", 0)["changes"], [])
        with self.assertRaises(core.UserError):
            intake.cancel_request(self.receiver, rid, "가상 정정")

    def test_assignment_edit_payment_result_cancel_refund_without_version_dependency(self):
        rid = self.request()
        self.sync()
        crew = service.save_crew(self.owner, {"name": "가상 솔 수거팀"})
        service.confirm_plan(self.owner, DAY, {crew: [{"request_id": rid}]})
        self.sync()
        rec = self.peer.get_received(self.receiver, SENDER, rid)
        self.assertEqual((rec["crew_id"], rec["crew_name"], rec["status"]), (crew, "가상 솔 수거팀", "ASSIGNED"))
        service.save_crew(self.owner, {"id": crew, "name": "가상 별칭 수거팀"})
        self.sync()
        self.assertEqual(self.peer.get_received(self.receiver, SENDER, rid)["crew_name"], "가상 별칭 수거팀")
        price = self.fee["price"] * 3
        payments.add_payment(self.owner, rid, {"amount": price, "method": "현장 현금", "note": "공유 제외 결제 메모"})
        self.sync()
        paid = self.peer.get_received(self.receiver, SENDER, rid)
        self.assertEqual((paid["req_ver"], paid["paid_total"], paid["pay_status"]), (rec["req_ver"], price, "PAID"))
        self.assertGreater(paid["revision"], rec["revision"])
        self.owner.execute("""INSERT INTO result_import (id,channel,device_id,package_sha256,imported_at)
                              VALUES ('fixture-result','USB','fixture-phone','fixture-hash',?)""", (core.now(),))
        with core.tx(self.owner):
            for seq, kind, body in (
                (1, "ITEM_RESULT", {"line_id": rec["items"][0]["line_id"], "qty_confirmed": 3, "qty_collected": 1,
                                    "reason": "공유 제외 현장 메모"}),
                (2, "FIELD_ITEM_ADD", {"line_id": "field-fixture", "name": "가상 현장 품목", "qty": 1}),
            ):
                self.owner.execute("""INSERT INTO result_event
                    (event_id,import_id,device_id,device_seq,request_id,assign_ver,kind,body_json,apply_status)
                    VALUES (?,'fixture-result','fixture-phone',?,?,1,?,?,'APPLIED')""",
                    (f"result-{seq}", seq, rid, kind, json.dumps(body, ensure_ascii=False)))
        refreshed = self.sync()
        self.assertNotIn("공유 제외", json.dumps(refreshed, ensure_ascii=False))
        rec = self.peer.get_received(self.receiver, SENDER, rid)
        self.assertEqual([(i["kind"], i["qty_collected"]) for i in rec["items"]], [("RECEIVED", 1), ("FIELD", 0)])
        if not core.one(self.owner, "SELECT 1 AS x FROM app_user WHERE username='fixture-admin'"):
            users.create_user(self.owner, "fixture-admin", "가상 관리자", "ADMIN", "fixture-password-test-123")
        token = core.ACTOR.set("fixture-admin")  # 수거한 품목이 있는 접수의 취소는 운영 관리자만 한다(0.14.80)
        try:
            intake.cancel_request(self.owner, rid, "가상 취소", code="OTHER")
        finally:
            core.ACTOR.reset(token)
        self.sync()
        rec = self.peer.get_received(self.receiver, SENDER, rid)
        self.assertEqual((rec["status"], rec["pay_status"]), ("CANCELLED", "REFUND_NEEDED"))
        self.assertEqual(rec["refunds"], [{"status": "DRAFT", "count": 1, "amount": price}])
        self.owner.execute("UPDATE refund_case SET status='REQUESTED',account_last4='9876',note='공유 제외 환불 메모' WHERE request_id=?", (rid,))
        updated = self.sync()
        self.assertNotIn("9876", json.dumps(updated, ensure_ascii=False))
        self.assertEqual(self.peer.get_received(self.receiver, SENDER, rid)["refunds"][0]["status"], "REQUESTED")

    def test_reassignment_purge_rollback_and_retries_remove_disallowed_pii(self):
        rid = self.request()
        unrelated = self.request("다른동", B)
        initial = self.sync()
        with self.assertRaises(RuntimeError), core.tx(self.owner):
            intake.set_requests_dong(self.owner, [rid], B, "가상 단계 취소")
            raise RuntimeError("시험용 롤백")
        self.assertEqual(self.export(A, initial["upto"])["changes"], [])
        intake.set_requests_dong(self.owner, [rid], B, "가상 이관")
        self.owner.execute("UPDATE request SET name='이관 후 비공개' WHERE id=?", (rid,))
        tombstone = self.sync()
        self.assertEqual(tombstone["changes"], [{"seq": tombstone["upto"], "op": "delete", "id": rid}])
        self.assertNotIn(unrelated, json.dumps(tombstone))
        self.assertNotIn("비공개", json.dumps(self.export(A), ensure_ascii=False))
        self.assertEqual(self.peer.list_received(self.receiver), [])
        self.assertEqual(self.peer.apply_changes(self.receiver, SENDER, A, initial), tombstone["upto"])
        with self.assertRaises(KeyError):
            self.peer.get_received(self.receiver, SENDER, rid)
        self.sync(B, sender="b-fixture")
        self.assertEqual(self.peer.get_received(self.receiver, "b-fixture", rid)["name"], "이관 후 비공개")
        with core.tx(self.owner):
            privacy.pseudonymize(self.owner, rid, core.now())
        removed = self.sync(B, sender="b-fixture")
        self.assertEqual([(c["seq"],c["op"],c["id"]) for c in removed["changes"]], [(removed["upto"], "purge", rid)])
        self.assertEqual(set(removed["changes"][0]), {"seq","op","id","proof"})
        self.assertNotIn("이관 후 비공개", json.dumps(self.export("*"), ensure_ascii=False))
        self.assertEqual({r["id"] for r in self.peer.list_received(self.receiver)}, {unrelated})
        self.assertEqual(self.export(A, tombstone["upto"])["changes"], [])

    def test_verified_purge_blocks_a_reapproved_backup_but_cannot_erase_an_independent_owner(self):
        rid = self.request()
        original = self.sync("*", LOW)
        change = original["changes"][0]
        self.assertIn("lineage", change, "원본 PC가 파기 전에 공개하는 일방향 지문이 필요합니다.")
        self.assertRegex(change["lineage"], r"^[0-9a-f]{64}$")
        backup = store.backup_to(self.owner, self.root / "stale.dgbak", "synthetic-backup-key")
        restored, _ = store.open_backup(backup, "synthetic-backup-key")
        self.addCleanup(restored.close)
        # 다른 PC가 같은 단독 접수 ID·옛 인쇄번호를 원본으로 받아도 증명은 별도다.
        other = self.database("other-origin")
        area.save_dong(other, {"name": A})
        self.field_copy(other, rid)
        unrelated = self.peer.export_changes(other, HIGH, "*", 0)
        twin = unrelated["changes"][0]
        self.assertEqual(twin["record"]["receipt_no"], change["record"]["receipt_no"])
        self.assertNotEqual(twin["lineage"], change["lineage"])
        self.peer.apply_changes(self.receiver, HIGH, "*", unrelated)
        previous = original["upto"]
        forged = dict(after=previous, upto=previous+1, more=False,
                      changes=[dict(seq=previous+1, id=rid,op="purge",proof="0"*64)])
        with self.assertRaises(ValueError):
            self.peer.apply_changes(self.receiver, LOW, "*", forged)
        self.assertEqual(self.peer.received_cursor(self.receiver, LOW), previous)
        with core.tx(self.owner):
            privacy.pseudonymize(self.owner, rid, core.now())
        purged = self.export("*", previous)
        self.assertEqual(purged["changes"][0]["op"], "purge")
        proof = purged["changes"][0]["proof"]
        self.assertRegex(proof, r"^[0-9a-f]{64}$")
        self.assertNotIn(proof, json.dumps(original))
        # 증명을 들은 제3자가 처음 자처한 접수로는 다른 곳에서 본 사본을 지울 수 없다.
        new_claim = copy.deepcopy(purged)
        new_claim["after"] = 0
        self.peer.apply_changes(self.receiver, "unknown-source", "*", new_claim)
        self.assertEqual(self.receiver.execute("SELECT COUNT(*) FROM peer_record_suppressed").fetchone()[0], 0)
        self.assertEqual(len(self.peer.list_received(self.receiver)), 2)
        self.peer.apply_changes(self.receiver, LOW, "*", purged)
        self.assertEqual([r["peer_id"] for r in self.peer.list_received(self.receiver)], [HIGH])
        self.peer.clear_peer(self.receiver, LOW)
        stale = self.peer.export_changes(restored, "new-recipient", "*", 0)
        self.assertEqual(stale["changes"][0]["lineage"], change["lineage"])
        self.peer.apply_changes(self.receiver, "new-certificate", "*", stale)
        self.assertEqual(self.peer.received_cursor(self.receiver, "new-certificate"), stale["upto"])
        self.assertEqual([r["peer_id"] for r in self.peer.list_received(self.receiver)], [HIGH])
        self.assertEqual(self.receiver.execute("SELECT lineage FROM peer_record_suppressed").fetchall(), [(change["lineage"],)])
        self.assertEqual([r[1] for r in self.receiver.execute("PRAGMA table_info(peer_record_suppressed)")], ["lineage"])

    def test_scope_transfer_allows_authorized_return_without_a_purge_marker(self):
        rid = self.request()
        original = self.sync()
        self.assertIn("lineage", original["changes"][0])
        intake.set_requests_dong(self.owner,[rid],B,"가상 이관")
        self.assertEqual(self.sync()["changes"][0]["op"], "delete")
        self.assertEqual(self.receiver.execute("SELECT count(*) FROM peer_record_suppressed").fetchone()[0], 0)
        intake.set_requests_dong(self.owner,[rid],A,"가상 재이관")
        returned = self.sync()
        self.assertEqual(returned["changes"][0]["lineage"], original["changes"][0]["lineage"])
        self.assertEqual(self.peer.get_received(self.receiver, SENDER, rid)["name"], "가상주민솔")

    def test_pre_sync_backup_with_the_same_original_pc_key_recovers_the_same_lineage(self):
        prev = [m for m in store.MIGRATIONS if m[0] <= 18]
        with patch.object(store, "MIGRATIONS", prev), patch.object(store, "LATEST", 18):
            old = self.database("prior-to-sync")
            service.ensure_pc_keys(old)
            area.save_dong(old, {"name": A})
            self.request(con=old)
            file = store.backup_to(old, self.root / "v18.dgbak", "synthetic-before-v19")
            old.close()
        migrated = self.database("prior-to-sync", create=False)
        restored, _ = store.open_backup(file, "synthetic-before-v19")
        self.addCleanup(restored.close)
        store.run_migrations(restored)
        first = self.peer.export_changes(migrated, LOW, "*", 0)["changes"][0]
        again = self.peer.export_changes(restored, HIGH, "*", 0)["changes"][0]
        self.assertEqual((first["id"], first["lineage"]), (again["id"], again["lineage"]))

    def test_legacy_solo_request_id_with_leading_hyphen_remains_readable(self):
        rid = "-legacy12"
        entry = {"request_id": rid, "receipt_no": "DG-20260101-0001", "name": "가상 옛접수",
                 "phone": "01000000001", "address": "가상 예시로", "dong": A, "items": [{"name": "가상 의자", "qty": 1}]}
        saved = results.import_solo(self.owner, b"legacy-id-fixture", "", opened={"state": {"mode": "SOLO", "requests": [entry]}})
        self.assertEqual(saved["requests"], 1)
        self.sync()
        self.assertEqual(self.peer.get_received(self.receiver, SENDER, rid)["id"], rid)

    def test_records_born_separately_after_db_copy_have_distinct_purge_proofs(self):
        path = store.backup_to(self.owner, self.root / "before-intake.dgbak", "synthetic-fork")
        cloned, _ = store.open_backup(path, "synthetic-fork")
        self.addCleanup(cloned.close)
        rid = self.request()
        self.field_copy(cloned, rid)
        original = self.export("*")["changes"][0]
        other = self.peer.export_changes(cloned, HIGH, "*", 0)["changes"][0]
        self.assertEqual((original["id"],original["record"]["receipt_no"]), (other["id"],other["record"]["receipt_no"]))
        self.assertNotEqual(original["lineage"],other["lineage"])

    def test_pages_overlap_replay_gaps_and_atomic_invalid_batch(self):
        ids = [self.request(str(i)) for i in range(3)]
        first = self.export(limit=1)
        self.assertEqual((len(first["changes"]), first["more"]), (1, True))
        second = self.export(after=first["upto"], limit=1)
        third = self.export(after=second["upto"], limit=1)
        self.assertFalse(third["more"])
        with self.assertRaises(ValueError):
            self.peer.apply_changes(self.receiver, SENDER, A, second)
        self.assertEqual(self.peer.received_cursor(self.receiver, SENDER), 0)
        self.peer.apply_changes(self.receiver, SENDER, A, first)
        self.assertEqual(self.peer.apply_changes(self.receiver, SENDER, A, first), first["upto"])
        with self.assertRaises(ValueError):
            self.peer.apply_changes(self.receiver, SENDER, A, self.export(limit=2))
        self.assertEqual(self.peer.received_cursor(self.receiver, SENDER), first["upto"])
        tail = self.export(after=first["upto"])
        invalid = []
        for mutate in (
            lambda b: b.update(extra=True),
            lambda b: b.update(more=1),
            lambda b: b.update(upto=2**63),
            lambda b: b.update(changes=[]),
            lambda b: b["changes"].reverse(),
            lambda b: b["changes"][-1].update(seq=b["changes"][0]["seq"]),
            lambda b: b["changes"][-1].update(op="unknown"),
            lambda b: b["changes"][-1].update(id=ids[0]),
            lambda b: b["changes"][-1]["record"].update(dong=B),
            lambda b: b["changes"][-1]["record"].update(contact_log=[]),
            lambda b: b["changes"][-1]["record"].update(req_ver=True),
            lambda b: b["changes"][-1]["record"].update(status="ALIEN"),
            lambda b: b["changes"][-1]["record"].update(items="bad"),
            lambda b: b["changes"][-1]["record"]["items"][0].update(qty_collected=-1),
            lambda b: b["changes"][-1]["record"].update(refunds=[{"status": "PAID", "count": 1, "amount": -1}]),
        ):
            value = copy.deepcopy(tail)
            mutate(value)
            invalid.append(value)
        for i, value in enumerate(invalid):
            with self.subTest(i=i), self.assertRaises(ValueError):
                self.peer.apply_changes(self.receiver, SENDER, A, value)
        self.assertEqual(self.peer.received_cursor(self.receiver, SENDER), first["upto"])
        self.assertEqual(len(self.peer.list_received(self.receiver)), 1)
        self.peer.apply_changes(self.receiver, SENDER, A, tail)
        self.assertEqual({r["id"] for r in self.peer.list_received(self.receiver)}, set(ids))
        ordered = self.peer.list_received(self.receiver)
        for offset in range(4):
            self.assertEqual(self.peer.list_received(self.receiver, limit=1, offset=offset), ordered[offset:offset+1])
        for invalid in (0, 202, True):
            with self.assertRaises(ValueError):
                self.peer.list_received(self.receiver, limit=invalid)
        with self.assertRaises(ValueError):
            self.peer.list_received(self.receiver, offset=-1)
        self.assertEqual(self.export(after=tail["upto"]), dict(after=tail["upto"], upto=tail["upto"], changes=[], more=False))

    def test_distinct_sources_and_clear_cursor_for_new_scope(self):
        rid = self.request()
        self.sync()
        self.sync(sender="second-source")
        with self.assertRaises(ValueError):
            self.peer.apply_changes(self.receiver, SENDER, "*", self.export("*"))
        with self.assertRaises(RuntimeError), core.tx(self.receiver):
            self.peer.clear_peer(self.receiver, SENDER)
            raise RuntimeError("가상 롤백")
        self.assertGreater(self.peer.received_cursor(self.receiver, SENDER), 0)
        self.peer.clear_peer(self.receiver, SENDER)
        self.assertEqual(self.peer.received_cursor(self.receiver, SENDER), 0)
        self.assertEqual([r["peer_id"] for r in self.peer.list_received(self.receiver)], ["second-source"])
        rid_b = self.request("별", B)
        self.sync(B)
        self.assertEqual({(r["peer_id"], r["id"]) for r in self.peer.list_received(self.receiver)},
                         {("second-source", rid), (SENDER, rid_b)})

    def test_stale_request_version_cannot_replace_an_owner_edit(self):
        rid = self.request()
        self.sync()
        original = intake.get_request(self.owner, rid)
        intake.update_request(self.owner, rid, {**original, "name": "가상 정정 주민"}, "가상 정정 확인")
        self.sync()
        current = self.peer.get_received(self.receiver, SENDER, rid)
        self.assertEqual((current["req_ver"], current["name"]), (2, "가상 정정 주민"))
        payments.add_payment(self.owner, rid, {"amount": self.fee["price"], "method": "현장 현금"})
        batch = self.export(after=current["revision"])
        stale = copy.deepcopy(batch)
        stale["changes"][0]["record"].update(req_ver=1, name=original["name"])
        with self.assertRaises(ValueError):
            self.peer.apply_changes(self.receiver, SENDER, A, stale)
        self.assertEqual(self.peer.get_received(self.receiver, SENDER, rid), current)
        self.assertEqual(self.peer.apply_changes(self.receiver, SENDER, A, batch), batch["upto"])

    def test_large_pages_split_with_no_cursor_skip_when_one_record_is_oversize(self):
        ids = [self.request(str(i)) for i in range(3)]
        for rid in ids[:2]:
            self.owner.execute("UPDATE request SET address=? WHERE id=?", ("가" * 180000, rid))
        self.owner.execute("UPDATE request SET address=? WHERE id=?", ("a" * (self.peer.MAX_BATCH_BYTES + 1), ids[2]))
        cursor = 0
        for rid in ids[:2]:
            page = self.export(after=cursor)
            self.assertEqual([c["id"] for c in page["changes"]], [rid])
            self.assertTrue(page["more"])
            self.assertLessEqual(len(json.dumps(page, ensure_ascii=False, separators=(",", ":")).encode()), self.peer.MAX_BATCH_BYTES)
            cursor = self.peer.apply_changes(self.receiver, SENDER, A, page)
        with self.assertRaises(ValueError):
            self.export(after=cursor)
        self.assertEqual(self.peer.received_cursor(self.receiver, SENDER), cursor)
        self.owner.execute("UPDATE request SET address='가상 정정 주소' WHERE id=?", (ids[2],))
        last = self.sync()
        self.assertEqual([c["id"] for c in last["changes"]], ids[2:])
        self.assertFalse(last["more"])

    def test_failed_db_write_and_cross_source_record_id_are_isolated(self):
        ids = [self.request(str(i)) for i in range(2)]
        self.receiver.execute("""CREATE TEMP TRIGGER abort_fixture BEFORE INSERT ON peer_record_received
            WHEN EXISTS (SELECT 1 FROM peer_record_received)
            BEGIN SELECT RAISE(ABORT,'시험용 쓰기 중단'); END""")
        batch = self.export()
        with self.assertRaises(store.dbapi.IntegrityError):
            self.peer.apply_changes(self.receiver, SENDER, A, batch)
        self.assertEqual(self.peer.received_cursor(self.receiver, SENDER), 0)
        self.assertEqual(self.peer.list_received(self.receiver), [])
        self.receiver.execute("DROP TRIGGER abort_fixture")
        self.peer.apply_changes(self.receiver, SENDER, A, batch)
        area.save_dong(self.receiver, {"name": A})
        local = self.request("수신처 원본", con=self.receiver)
        # 가장 오래된 앱에서 받은 접수와 서버에 이미 있는 원본 ID가 같아도 출처별로 읽는다.
        impersonating = copy.deepcopy(batch)
        impersonating["changes"][0]["id"] = local
        impersonating["changes"][0]["record"].update(id=local, name="다른 출처의 같은 ID")
        self.peer.apply_changes(self.receiver, "other-source", A, impersonating)
        self.assertEqual(intake.get_request(self.receiver, local)["name"], "가상주민수신처 원본")
        self.assertEqual(self.peer.get_received(self.receiver, "other-source", local)["name"], "다른 출처의 같은 ID")
        self.assertEqual({c["id"] for c in self.peer.export_changes(self.receiver, SENDER, A, 0)["changes"]}, {local})
        self.assertEqual({r["id"] for r in self.peer.list_received(self.receiver) if r["peer_id"] == SENDER}, set(ids))

    def test_registered_legacy_dong_and_live_snapshot_while_owner_reassigns(self):
        rid = self.request()
        legacy = "가상옛동"
        self.owner.execute("UPDATE request SET dong=? WHERE id=?", (legacy, rid))
        self.sync("*")
        self.assertIsNone(self.peer.get_received(self.receiver, SENDER, rid)["dong_id"])
        did = area.save_dong(self.owner, {"name": legacy})
        registered = self.sync("*")
        self.assertEqual([x["id"] for x in registered["changes"]], [rid])
        self.assertEqual(self.peer.get_received(self.receiver, SENDER, rid)["dong_id"], did)

        reader = self.database("owner", create=False, readonly=True)
        first_read = self.peer._snapshot

        def move_during_snapshot(con, record_id, scope):
            intake.set_requests_dong(self.owner, [rid], B, "가상 동 이관")
            self.owner.execute("UPDATE request SET name='이관 뒤 비공개' WHERE id=?", (rid,))
            return first_read(con, record_id, scope)

        with patch.object(self.peer, "_snapshot", side_effect=move_during_snapshot):
            before = self.peer.export_changes(reader, RECEIVER, legacy, 0)
        self.assertEqual((before["changes"][0]["op"], before["changes"][0]["record"]["name"]), ("upsert", "가상주민솔"))
        after = self.peer.export_changes(reader, RECEIVER, legacy, before["upto"])
        self.assertEqual(after["changes"], [{"id": rid, "seq": after["upto"], "op": "delete"}])

    def test_simultaneous_retry_locks_on_the_same_source_cursor(self):
        self.request()
        batch = self.export()
        other = self.database("receiver", create=False)
        with ThreadPoolExecutor(2) as pool:
            pending = [pool.submit(self.peer.apply_changes, con, SENDER, A, batch) for con in (self.receiver, other)]
            self.assertEqual([future.result(timeout=5) for future in pending], [batch["upto"]] * 2)
        self.assertEqual(len(self.peer.list_received(self.receiver)), 1)

    def test_previous_schema_migrates_real_requests_once(self):
        prev = [step for step in store.MIGRATIONS if step[0] <= 18]
        with patch.object(store, "LATEST", 18), patch.object(store, "MIGRATIONS", prev):
            old = self.database("previous")
            area.save_dong(old, {"name": A})
            rid = self.request(con=old)
            old.close()
        with patch.object(store, "_TEST_FAIL_STEP", 19), self.assertRaises(RuntimeError):
            self.database("previous", create=False)
        undone = self.database("previous", create=False, readonly=True)
        self.assertEqual(undone.execute("PRAGMA user_version").fetchone()[0], 18)
        self.assertIsNone(undone.execute("SELECT name FROM sqlite_master WHERE name='peer_record_head'").fetchone())
        undone.close()
        migrated = self.database("previous", create=False)
        self.assertGreaterEqual(migrated.execute("PRAGMA user_version").fetchone()[0], 19)
        batch = self.peer.export_changes(migrated, RECEIVER, A, 0)
        self.assertEqual([c["id"] for c in batch["changes"]], [rid])
        migrated.close()
        reopened = self.database("previous", create=False)
        self.assertEqual(self.peer.export_changes(reopened, RECEIVER, A, 0), batch)


if __name__ == "__main__":
    unittest.main()
