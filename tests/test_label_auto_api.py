"""실제 서명 결과 반영과 동별 번호 배정·권한을 함께 검사한다."""
import hashlib
import json
import os
import unittest
import datetime as dt
import uuid
import zlib

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

import test_label_usage_api as fixture
from dgpc import area, close, core as C, official_forms, results, server as SV


class LabelAutoAPITests(fixture.UsageHTTPCase):
    def test_signed_visit_preserved_but_not_closed_until_stock_on_actual_collection_day(self):
        dong = area.get_dong(self.con, "충장동")
        r, line = self.request(qty=2)
        seal, event = self.phone(r)
        day = (dt.date.fromisoformat(C.today_kst()) - dt.timedelta(days=2)).isoformat()
        events = [event("STICKER_CHECK", {"line_id": line, "result": "OK"}),
                  event("ITEM_RESULT", {"line_id": line, "qty_confirmed": 2, "qty_collected": 2}),
                  event("ATTEMPT", {"outcome": "DONE"})]
        for e in events:
            e["device_ts"] = day + "T01:00:00Z"
        package = seal(events)
        status, saved, _ = self.post("import/result", package, self.admin_cookie)
        self.assertEqual((status, saved["applied"], saved["labels_pending"]), (200, 3, 2))
        self.assertTrue(saved["release_code"])
        self.assertEqual(self.con.execute("SELECT count(*) FROM result_event WHERE request_id=?", (r["id"],)).fetchone()[0], 3)
        self.assertEqual(close.day_summary(self.con, day, "")["labels_pending"], 0)
        progress = self.get("requests/" + r["id"], self.admin_cookie)[1]["progress"]
        self.assertEqual((progress["labels_pending"], progress["labels_unchecked"]), (2, 0), "실물은 확인했고 재고만 없음")
        for start, end, received, pending in (("0300", "0301", C.today_kst(), 2), ("0306", "0306", day, 1), ("0311", "0311", day, 0)):
            self.assertEqual(self.post("numbered-labels/receive", {"start": start, "end": end, "dong_id": dong["id"],
                "received_on": received}, self.admin_cookie)[0], 200)
            d = close.day_summary(self.con, day)
            self.assertEqual(d["labels_pending"], pending)
            self.assertEqual(official_forms.monthly_data(self.con, dong["id"], day[:7])["totals"]["pending_labels"], pending)
            if pending:
                self.assertEqual(d["label_holds"][0]["id"], r["id"])
                with self.assertRaisesRegex(C.UserError, "배출표"):
                    close.close_day(self.con, day)
                self.assertFalse(C.close_info(self.con, day))
        self.assertEqual(close.close_day(self.con, day)["seq"], 1)
        self.assertTrue(self.post("import/result", package, self.admin_cookie)[1]["duplicate_file"])
        self.assertEqual(self.con.execute("SELECT count(*) FROM numbered_label_event WHERE action='USE'").fetchone()[0], 2)

    def test_missing_physical_check_holds_stock_and_old_approval_until_reconciled(self):
        today = C.today_kst()
        self.receive_collection_stock()
        r, line = self.request(qty=2)
        self.addCleanup(C.ACTOR.reset, C.ACTOR.set("담당"))
        close.close_day(self.con, today)
        seal, event = self.phone(r)
        package = seal([event("ITEM_RESULT", {"line_id": line, "qty_confirmed": 2, "qty_collected": 2}),
                        event("ATTEMPT", {"outcome": "DONE"})])
        data = self.post("import/result", package, self.admin_cookie)[1]
        self.assertEqual((data["labels_assigned"], data["labels_pending"]), (0, 2))

        def progress():
            detail = self.get("requests/" + r["id"], self.admin_cookie)[1]["progress"]
            listed, = [x["progress"] for x in self.get("requests?size=50", self.admin_cookie)[1]["rows"] if x["id"] == r["id"]]
            self.assertEqual(detail, listed)
            return detail.get("labels_pending"), detail.get("labels_unchecked")
        self.assertEqual(progress(), (2, 2), "재고는 있고 실물 확인만 기다림")
        C.ACTOR.set("팀장")
        with self.assertRaisesRegex(C.UserError, "배출표"):
            close.approve_close(self.con, today)
        self.assertEqual(self.get("label-auto?issues_page=1", self.admin_cookie)[1]["pending"], 2)
        self.assertEqual(self.post("label-auto/sync", {}, self.admin_cookie)[1]["pending"], 2)
        row, = self.get("label-auto?issues_page=1", self.admin_cookie)[1]["issues"]["rows"]
        self.assertEqual(row["unchecked"], 2)
        self.assertIn("PHYSICAL", row["reasons"])
        body = {"request_id": row["request_id"], "date": row["date"], "basis": row["basis"],
                "checked": True, "client_req_id": str(uuid.uuid4())}
        for changed in ({"checked": False}, {"basis": "old-screen"}, {"date": "2021-02-03"}):
            self.assertIn(self.post("label-auto/confirm", {**body, **changed}, self.admin_cookie)[0], (400, 409))
        for _ in range(2):
            status, confirmed, _ = self.post("label-auto/confirm", body, self.worker_cookie)
            self.assertEqual(status, 200, confirmed)
            self.assertEqual(confirmed["new_assigned"], 2)
        self.assertEqual(self.get("label-auto?issues_page=1", self.admin_cookie)[1]["pending"], 0)
        self.assertEqual(self.con.execute("SELECT count(*) FROM numbered_label_event WHERE action='USE'").fetchone()[0], 2)
        self.assertEqual(self.con.execute("SELECT count(*) FROM audit_log WHERE action='CHECK_LABELS'").fetchone()[0], 1)
        self.assertEqual(close.day_summary(self.con, today)["labels_pending"], 0)
        self.assertEqual(progress(), (None, None))

    def test_phone_result_saved_again_with_the_check_releases_the_hold(self):
        today = C.today_kst()
        self.receive_collection_stock()
        r, line = self.request(qty=2)
        seal, event = self.phone(r)
        first = seal([event("ITEM_RESULT", {"line_id": line, "qty_confirmed": 2, "qty_collected": 2}), event("ATTEMPT", {"outcome": "DONE"})])
        self.assertEqual(self.post("import/result", first, self.admin_cookie)[1]["labels_pending"], 2)
        again = self.post("import/result", seal([event("ATTEMPT", {"outcome": "DONE", "labels_checked": True, "labels_from": {line: 0}})]), self.admin_cookie)[1]
        self.assertEqual((again["applied"], again["labels_pending"]), (1, 0))
        self.assertEqual(close.day_summary(self.con, today)["labels_pending"], 0)
        self.assertEqual(self.con.execute("SELECT count(*) FROM numbered_label_event WHERE action='USE'").fetchone()[0], 2)

    def test_missing_sticker_stays_on_hold_after_the_general_check_is_saved_again(self):
        self.receive_collection_stock()
        r, line = self.request(qty=2)
        seal, event = self.phone(r)
        self.post("import/result", seal([event("STICKER_CHECK", {"line_id": line, "result": "MISSING", "decision": "COLLECT"}),
                                         event("ITEM_RESULT", {"line_id": line, "qty_confirmed": 2, "qty_collected": 2}),
                                         event("ATTEMPT", {"outcome": "DONE", "labels_checked": True})]), self.admin_cookie)
        again = self.post("import/result", seal([event("ATTEMPT", {"outcome": "DONE", "labels_checked": True, "labels_from": {line: 0}})]), self.admin_cookie)[1]
        self.assertEqual((again["applied"], again["labels_pending"]), (1, 2))
        self.assertEqual(self.con.execute("SELECT count(*) FROM numbered_label_event WHERE action='USE'").fetchone()[0], 0)

    def test_solo_backup_check_follows_the_item_when_its_row_id_is_replaced(self):
        """단독 백업의 품목 행 ID가 PC에 이미 있어 새 ID로 바뀌어도, 휴대폰에서 확인한 범위는 그 품목을 따라간다."""
        self.receive_collection_stock()
        r, line = self.request(qty=2)
        item, rid, ts = r["items"][0], str(uuid.uuid4()), C.now()
        def event(seq, kind, body):
            return {"event_id": str(uuid.uuid4()), "seq": seq, "request_id": rid, "kind": kind, "body": body, "ts": ts}
        state = {"mode": "SOLO", "requests": [{"request_id": rid, "receipt_no": "DG-20260802-0001", "name": "가상겹침", "phone": "01000007402",
            "address": "가상시 동구 예시로 10", "dong": r["dong"], "status": "RECEIVED",
            "items": [{"line_id": line, "fee_rate_id": item["fee_rate_id"], "name": item["name"], "spec": item["spec"], "qty": 2}]}],
            "events": [event(1, "ITEM_RESULT", {"line_id": line, "line_kind": "RECEIVED", "qty_confirmed": 2, "qty_collected": 2, "reason": ""}),
                       event(2, "ATTEMPT", {"outcome": "DONE", "labels_checked": True, "labels_from": {line: 0}})]}
        salt, iv = os.urandom(16), os.urandom(12)
        comp = zlib.compressobj(wbits=-15)
        plain = comp.compress(json.dumps({"format": "dg.backup/1", "created_at": ts, "state": state, "photos": {}}).encode()) + comp.flush()
        key = hashlib.pbkdf2_hmac("sha256", b"solo-pass-1", salt, 600000, 32)
        saved = results.import_solo(self.con, b"DGB1" + salt + iv + AESGCM(key).encrypt(iv, plain, b"DGB1"), "solo-pass-1")
        self.assertEqual((saved["requests"], saved["lines_renumbered"]), (1, 1))
        self.assertEqual((saved["labels_assigned"], saved["labels_pending"]), (2, 0))

    def test_pending_list_is_optional_read_only_and_scoped_by_dong(self):
        dong = area.get_dong(self.con, "충장동")
        other = area.get_dong(self.con, "동명동")
        r, line = self.request()
        self.result(r, line, 2)
        self.assertNotIn("issues", self.get("label-auto", self.admin_cookie)[1])
        for _ in range(2):
            status, data = self.get("label-auto?issues_page=99&dong_id=" + dong["id"], self.worker_cookie)
            self.assertEqual(status, 200, data)
            self.assertEqual((data["issues"]["total"], data["issues"]["page"]), (1, 1))
            row, = data["issues"]["rows"]
            self.assertEqual((row["request_id"], row["pending"]), (r["id"], 2))
            self.assertNotIn("phone", row)
            self.assertNotIn("address", row)
        self.assertEqual(self.get("label-auto?issues_page=1&dong_id=" + other["id"], self.admin_cookie)[1]["issues"]["rows"], [])
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM numbered_label_allocation").fetchone()[0], 0)
        self.assertEqual(self.get("label-auto?issues_page=invalid", self.admin_cookie)[0], 400)

    def test_signed_import_automatically_assigns_dongs_stock_once(self):
        dong = area.get_dong(self.con, "충장동")
        status, received, _ = self.post("numbered-labels/receive", {"start": "0401", "end": "0403", "dong_id": dong["id"], "received_on": C.today_kst()}, self.admin_cookie)
        self.assertEqual(status, 200, received)
        self.assertEqual(C.one(self.con, "SELECT stock_dong_id FROM numbered_label WHERE number_key='401'")["stock_dong_id"], dong["id"])
        r, line = self.request()
        seal, event = self.phone(r)
        events = [event("ITEM_RESULT", {"line_id": line, "qty_confirmed": 3, "qty_collected": 2}),
                  event("ATTEMPT", {"outcome": "PARTIAL", "labels_checked": True})]
        package = seal(events)
        for _ in range(2):
            status, imported, _ = self.post("import/result", package, self.admin_cookie)
            self.assertEqual(status, 200, imported)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM numbered_label_allocation WHERE voided_at IS NULL").fetchone()[0], 2)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM numbered_label_event WHERE action='USE'").fetchone()[0], 2)
        status, summary = self.get("label-auto?dong_id=" + dong["id"], self.admin_cookie)
        self.assertEqual(status, 200, summary)
        self.assertEqual((summary["required"], summary["assigned"], summary["pending"]), (2, 2, 0))

    def test_summary_and_assignment_routes_have_expected_permissions(self):
        self.assertEqual(self.get("label-auto", self.worker_cookie)[0], 200)
        for role in ("ADMIN", "INTAKE", "LEAD", "FIELD", "DONG"):
            self.assertEqual(SV.allowed(role, "GET", "label-auto"), role in ("ADMIN", "INTAKE", "LEAD"))
            for path in ("label-auto/sync", "label-auto/confirm", "numbered-labels/stock-dong"):
                self.assertEqual(SV.allowed(role, "POST", path), role in ("ADMIN", "INTAKE"))
        self.assertEqual(self.get("label-auto?dong_id=missing", self.admin_cookie)[0], 400)


if __name__ == "__main__":
    unittest.main()
