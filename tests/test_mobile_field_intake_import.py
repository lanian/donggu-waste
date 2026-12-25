"""배차·등록 기기가 없는 휴대폰 현장 접수 파일을 PC가 검토한 뒤 한 번만 반영한다."""
import base64
import datetime as dt
import hashlib
import json
import os
import unittest
import uuid
import zlib

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import test_pc_session_revocation as fixtures
from dgpc import close, core, fees, field_intake_file, results, service


def encrypted(data, password="가상-시험-비밀번호"):
    salt, iv = os.urandom(16), os.urandom(12)
    key = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 600000, 32)
    compressor = zlib.compressobj(wbits=-15)
    plain = compressor.compress(json.dumps(data, ensure_ascii=False).encode()) + compressor.flush()
    return b"DGB1" + salt + iv + AESGCM(key).encrypt(iv, plain, b"DGB1")


class FieldIntakeImportTests(fixtures.SessionHTTPTestCase):
    def setUp(self):
        super().setUp()
        self.day = (dt.date.fromisoformat(core.today_kst()) - dt.timedelta(days=1)).isoformat()
        self.rate = next(r for r in fees.FEE_ROWS.values() if r["spec"] == "고정식 의자")
        self.entry = {
            "id": str(uuid.uuid4()), "kind": "intake", "name": "가상시험신청인", "phone": "01000001234",
            "address": "가상시험 배출주소", "dong": "충장동", "received_at": self.day + "T02:34:56.123Z",
            "items": [{"name": self.rate["name"], "qty": 3, "fee_rate_id": self.rate["id"],
                       "fee_version_id": fees.FEE_TABLE["version_id"]}, {"name": "시험미분류품", "qty": 2}],
        }
        self.payload = {"format": "dg.field-intake/1", "work_date": self.day, "entries": [self.entry]}
        self.password = "가상-시험-비밀번호"
        self.post_timeout = 15

    def upload(self, raw, *, preview=True, token=None, cookie=None, password=None, route="import/field-intakes"):
        headers = {"X-DG-Pass": base64.b64encode((password or self.password).encode()).decode(),
                   "Content-Type": "application/octet-stream"}
        if token is not None:
            headers["X-DG-Review"] = token
        return self.post(route + ("?preview=1" if preview else ""), raw,
                         self.worker_cookie if cookie is None else cookie, headers)[:2]

    def test_preview_apply_retry_and_office_review(self):
        raw = encrypted(self.payload)
        status, preview = self.upload(raw)
        self.assertEqual(status, 200, preview)
        self.assertEqual((preview["new"], preview["already"], preview["work_date"]), (1, 0, self.day))
        self.assertIn("6,000원", preview["rows"][0]["detail"])
        self.assertIn("단가 확인 대기", preview["rows"][0]["detail"])
        self.assertEqual(results.field_intakes(self.con), [])
        for token, cookie in [(None, self.worker_cookie), (preview["preview_token"], self.admin_cookie)]:
            self.assertNotEqual(self.upload(raw, preview=False, token=token, cookie=cookie)[0], 200)
        status, saved = self.upload(raw, preview=False, token=preview["preview_token"])
        self.assertEqual(status, 200, saved)
        self.assertEqual(saved["added"], 1)
        status, retry = self.upload(raw, preview=False, token=preview["preview_token"])
        self.assertEqual((status, retry["added"], retry["already"]), (200, 0, 1))
        r, = results.field_intakes(self.con)
        self.assertEqual((r["id"], r["planned_date"], r["received_at"], r["dong"], r["status"]),
                         (self.entry["id"], self.day, self.entry["received_at"], "충장동", "RECEIVED"))
        self.assertIsNone(core.one(self.con, "SELECT * FROM active_assignment WHERE request_id=?", (r["id"],)))
        items = service.get_request(self.con, r["id"])["items"]
        self.assertEqual([i["amount"] for i in items], [6000, None])
        results.check_field_intake(self.con, r["id"])
        self.assertEqual(results.field_intakes(self.con), [])
        different_wire = encrypted(self.payload)
        self.assertNotEqual(raw, different_wire)
        for packet in (raw, different_wire):
            status, review = self.upload(packet)
            self.assertEqual(status, 200, review)
            self.assertEqual((review["new"], review["already"]), (0, 1))
            status, saved = self.upload(packet, preview=False, token=review["preview_token"])
            self.assertEqual(status, 200, saved)
            self.assertEqual(saved["added"], 0)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM request").fetchone()[0], 1)
        self.assertEqual(results.field_intakes(self.con), [])
        for table, column in [("audit_log", "detail"), ("access_log", "filter")]:
            info = "\n".join(row[0] or "" for row in self.con.execute(f"SELECT {column} FROM {table}"))
            for private in (self.entry["name"], self.entry["phone"], self.entry["address"], self.password):
                self.assertNotIn(private, info)
        self.assertTrue(core.one(self.con, "SELECT id FROM access_log WHERE actor='session_worker' AND action='VIEW' AND filter LIKE '%현장 접수 파일%'"))

    def test_intake_file_after_the_close_is_marked_for_that_day(self):
        close.close_day(self.con, self.day, "가상 마감")
        raw = encrypted(self.payload)
        preview = self.upload(raw)[1]
        status, saved = self.upload(raw, preview=False, token=preview["preview_token"])
        self.assertEqual((status, saved["added"]), (200, 1), saved)
        edits = close.day_summary(self.con, self.day)["post_close_edits"]
        self.assertEqual([(e["action"], e["reason"]) for e in edits], [("RESULT_LATE", "출처 현장 접수 파일")])

    def test_legacy_legal_dong_is_reviewable_without_blocking_other_intakes(self):
        second = {**self.entry, "id": str(uuid.uuid4()), "dong": "가상법정동", "address": "가상 검증로 2"}
        raw = encrypted({**self.payload, "entries": [self.entry, second]})
        status, preview = self.upload(raw)
        self.assertEqual(status, 200, preview)
        self.assertEqual(preview["new"], 2)
        self.assertFalse(preview["rows"][0].get("check_dong"))
        self.assertTrue(preview["rows"][1]["check_dong"])
        self.assertIn("가상법정동", preview["rows"][1]["detail"])
        self.assertIn("행정동 확인", preview["rows"][1]["detail"])
        self.assertEqual(results.field_intakes(self.con), [])
        status, saved = self.upload(raw, preview=False, token=preview["preview_token"])
        self.assertEqual((status, saved["added"]), (200, 2))
        dongs = {r["id"]: r["dong"] for r in results.field_intakes(self.con)}
        self.assertEqual(dongs[self.entry["id"]], self.entry["dong"])
        self.assertFalse(dongs[second["id"]])
        status, retry = self.upload(raw)
        self.assertEqual((status, retry["already"], retry["new"]), (200, 2, 0))

    def test_wrong_files_password_scope_and_invalid_payload(self):
        raw = encrypted(self.payload)
        self.assertEqual(self.upload(raw, password="다른 비밀번호")[0], 400)
        self.assertEqual(self.upload(raw, route="import/solo")[0], 400)
        self.assertEqual(self.upload(raw, cookie="")[0], 401)
        with core.tx(self.con):
            self.con.execute("UPDATE app_user SET role='DONG' WHERE id=?", (self.worker_id,))
        self.assertEqual(self.upload(raw)[0], 403)
        for obj in [
            {**self.payload, "format": "dg.backup/1"},
            {**self.payload, "work_date": "2025-02-30"},
            {**self.payload, "entries": [self.entry, self.entry]},
            {**self.payload, "entries": [{**self.entry, "kind": "collection"}]},
            {**self.payload, "entries": [{**self.entry, "received_at": "today"}]},
            {**self.payload, "entries": [self.entry] * 501},
        ]:
            with self.subTest(shape=list(obj)):
                self.assertEqual(self.upload(encrypted(obj), cookie=self.admin_cookie)[0], 400)
        oversize_plain = encrypted({**self.payload, "padding": "가" * (field_intake_file.MAX_BYTES // 3 + 1)})
        status, err = self.upload(oversize_plain, cookie=self.admin_cookie)
        self.assertEqual(status, 400, err)
        self.assertIn("읽을 수 없습니다", err["error"])
        self.assertEqual(results.field_intakes(self.con), [])

    def test_disputed_same_id_blocks_whole_file_and_changed_file_requires_new_review(self):
        raw = encrypted(self.payload)
        status, review = self.upload(raw)
        self.assertEqual(status, 200, review)
        second = {**self.entry, "id": str(uuid.uuid4())}
        changed = encrypted({**self.payload, "entries": [second]})
        self.assertNotEqual(self.upload(changed, preview=False, token=review["preview_token"])[0], 200)
        self.assertEqual(self.upload(raw, preview=False, token=review["preview_token"])[0], 200)
        conflict = encrypted({**self.payload, "entries": [second, {**self.entry, "name": "가상정정"}]})
        status, detail = self.upload(conflict)
        self.assertIn(status, (400, 409), detail)
        self.assertIn("다른", detail["error"])
        self.assertNotEqual(self.upload(conflict, preview=False, token=review["preview_token"])[0], 200)
        self.assertEqual([r["name"] for r in results.field_intakes(self.con)], [self.entry["name"]])

    def test_repricing_after_preview_requires_renewed_approval(self):
        raw = encrypted(self.payload)
        status, old = self.upload(raw)
        self.assertEqual(status, 200, old)
        revision = fees.save_fee_draft(self.con, {
            "effective_from": core.today_kst(), "confirmed_by": "가상 작성자",
            "overrides": {self.rate["id"]: {"price": 2200, "reason": "가상 시험 수수료"}},
        })
        actor = core.ACTOR.set("가상 승인자")
        try:
            fees.approve_fee_revision(self.con, revision)
        finally:
            core.ACTOR.reset(actor)
        self.assertEqual(self.upload(raw, preview=False, token=old["preview_token"])[0], 409)
        self.assertEqual(results.field_intakes(self.con), [])
        status, current = self.upload(raw)
        self.assertEqual(status, 200, current)
        self.assertIn("6,600원", current["rows"][0]["detail"])
        self.assertEqual(self.upload(raw, preview=False, token=current["preview_token"])[0], 200)
        record = service.get_request(self.con, self.entry["id"])
        self.assertEqual([i["amount"] for i in record["items"]], [6600, None])

    def test_work_date_matches_captured_day_in_korea_at_midnight(self):
        previous = (dt.date.fromisoformat(self.day) - dt.timedelta(days=1)).isoformat()
        day_before = {**self.entry, "received_at": previous + "T14:59:59.999Z"}
        midnight = {**self.entry, "received_at": previous + "T15:00:00.000Z"}
        status, msg = self.upload(encrypted({**self.payload, "entries": [day_before]}))
        self.assertEqual(status, 400, msg)
        self.assertIn("업무일", msg["error"])
        status, good = self.upload(encrypted({**self.payload, "entries": [midnight]}))
        self.assertEqual(status, 200, good)
        self.assertEqual((good["work_date"], good["rows"][0]["received_at"]), (self.day, midnight["received_at"]))


if __name__ == "__main__":
    unittest.main()
