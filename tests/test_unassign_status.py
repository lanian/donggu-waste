"""배정이 풀린 접수의 상태와 단독 백업 취소일. 임시 암호화 장부와 가상 주민만 쓴다.

1. 일부 수거·미수거 뒤 재방문으로 다시 배정된 접수가 결과 없이 배정에서 풀리면(마감 이월, 배정에서 빠짐, 예정일 변경)
   '접수'가 아니라 마지막으로 반영된 결과 상태로 돌아가야 한다. 그래야 마감의 재방문 목록과 일부 수거 차액 환불 대상에 남는다.
2. 단독 방식 휴대폰 백업으로 들어온 취소 건에도 취소일과 취소 사유 코드가 있어야 완료일 기준 집계에 잡힌다.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import unittest
import uuid
import zlib
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "pc"))
from dgpc import (area, assign, close, core as C, devices, finance, intake, numbered_labels as NL, payments,  # noqa: E402
                  pc_collection, reports, results, store)
from dgpc.derive import payment_status  # noqa: E402
from dgpc.fees import FEE_ROWS  # noqa: E402

DONG = "가상수거동"
D1, D2, D3 = "2026-06-10", "2026-06-11", "2026-06-17"  # 첫 방문일, 재방문 배정일, 다시 잡은 날 (모두 지난 평일)


class Ledger(unittest.TestCase):
    """임시 장부 하나와 가상 동·배출표 재고."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="dg-unassign-")
        self.old_env = {k: os.environ.get(k) for k in ("DG_STATE", "DG_OUT", "DG_DB_KEY")}
        os.environ.update(DG_STATE=self.directory.name, DG_OUT=str(Path(self.directory.name) / "out"),
                          DG_DB_KEY="test-db-key-not-for-production")
        self.con = store.connect(create=True)
        self.actor = C.ACTOR.set("unassign_fixture")
        dong_id = area.save_dong(self.con, {"name": DONG})
        NL.receive_range(self.con, "0001", "0060", dong_id=dong_id, received_on="2026-05-01")
        self.fee = next(r["id"] for r in FEE_ROWS.values() if r["status"] == "CONFIRMED")
        self.crew = devices.save_crew(self.con, {"name": "가상 재방문팀"})
        self.people = 0

    def tearDown(self):
        C.ACTOR.reset(self.actor)
        self.con.close()
        for key, value in self.old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.directory.cleanup()

    def request(self, *, paid=True):
        """가상 접수 한 건(품목 3개, 예정일 D1). paid면 부과 금액을 모두 납부한 것으로 기록한다."""
        self.people += 1
        made = intake.create_request(self.con, {
            "name": f"가상주민{self.people}", "phone": f"0100000{self.people:04d}", "address": f"가상로 {self.people}",
            "planned_date": D1, "dong": DONG, "items": [{"fee_rate_id": self.fee, "qty": 3}]})
        if paid:
            payments.add_payment(self.con, made["id"], {"amount": payment_status(self.con, made["id"])["levied"],
                                                        "method": "현장 카드", "paid_on": D1})
        return made["id"]

    def collect(self, rid, qty):
        """PC 직접 수거 입력으로 첫 방문 결과를 남긴다(3개 중 qty개 수거)."""
        current = intake.get_request(self.con, rid)
        return pc_collection.save(self.con, rid, {
            "req_ver": current["req_ver"], "basis": current["collection"]["basis"], "labels_checked": True,
            "collected_on": D1, "reason": "가상 현장 확인", "client_req_id": str(uuid.uuid4()),
            "items": [{"line_id": line["line_id"], "qty": qty} for line in current["collection"]["lines"]]})["status"]

    def assign(self, day, *rids):
        assign.confirm_plan(self.con, day, {self.crew: [{"request_id": rid} for rid in rids]})

    def status(self, rid):
        return C.one(self.con, "SELECT status FROM request WHERE id=?", (rid,))["status"]

    def revisit_ids(self, day):
        return {row["id"] for row in close.day_summary(self.con, day)["revisit"]}

    def partial_after_revisit_assignment(self):
        """전액 납부 → 일부 수거 → 재방문 날짜(D2)로 다시 배정된 접수."""
        rid = self.request()
        self.assertEqual(self.collect(rid, 1), "PARTIAL")
        self.assign(D2, rid)
        self.assertEqual(self.status(rid), "ASSIGNED")
        return rid

    def assert_back_to_partial(self, rid, day):
        self.assertEqual(self.status(rid), "PARTIAL", "배정이 풀린 일부 수거 접수는 일부 수거 상태로 돌아와야 함")
        self.assertIsNone(C.one(self.con, "SELECT 1 AS x FROM active_assignment WHERE request_id=?", (rid,)))
        self.assertIn(rid, self.revisit_ids(day), "마감 요약의 재방문 목록에 다시 나와야 함")
        self.assertIn(rid, finance._partial_quotes(self.con), "일부 수거 차액 환불 대상에 다시 나와야 함")


class UnassignKeepsOutcome(Ledger):
    def test_carry_at_close_keeps_partial(self):
        rid = self.partial_after_revisit_assignment()
        carried, = close.close_day(self.con, D2)["carried"]
        self.assertEqual(carried["id"], rid)
        self.assert_back_to_partial(rid, carried["to"])

    def test_dropped_from_plan_keeps_partial_and_plain_request_returns_to_received(self):
        rid = self.request()
        self.assertEqual(self.collect(rid, 1), "PARTIAL")
        plain, stays = self.request(paid=False), self.request(paid=False)
        self.assign(D2, rid, plain, stays)
        self.assign(D2, stays)  # 같은 팀·날짜의 새 갱신본에서 두 건이 빠짐
        self.assert_back_to_partial(rid, D2)
        self.assertEqual(self.status(plain), "RECEIVED", "결과가 없던 접수는 지금처럼 접수 상태로")
        self.assertEqual(self.status(stays), "ASSIGNED")

    def test_bulk_reschedule_keeps_partial(self):
        rid = self.partial_after_revisit_assignment()
        intake.reschedule_requests(self.con, [rid], D3, "RESIDENT")
        self.assert_back_to_partial(rid, D3)

    def test_edit_planned_date_keeps_not_collected(self):
        rid = self.request()
        self.assertEqual(self.collect(rid, 0), "NOT_COLLECTED")
        self.assign(D2, rid)
        current = intake.get_request(self.con, rid)
        intake.update_request(self.con, rid, {
            "req_ver": current["req_ver"], "name": current["name"], "phone": current["phone"], "address": current["address"],
            "dong": DONG, "planned_date": D3,
            "items": [{"line_id": item["line_id"], "fee_rate_id": item["fee_rate_id"], "qty": item["qty"]} for item in current["items"]]},
            "가상 사유: 재방문 날짜 변경")
        self.assertEqual(self.status(rid), "NOT_COLLECTED")
        self.assertIn(rid, self.revisit_ids(D3))

    def test_revisit_appointment_keeps_partial(self):
        rid = self.partial_after_revisit_assignment()
        with C.tx(self.con):
            results._apply_revisit(self.con, rid, {"date": D3}, office=True)
        self.assert_back_to_partial(rid, D3)

    def test_request_without_result_still_returns_to_received(self):
        rid = self.request(paid=False)
        self.assign(D2, rid)
        close.close_day(self.con, D2)
        self.assertEqual(self.status(rid), "RECEIVED")


def solo_backup(requests, password):
    """단독 방식 휴대폰 백업(.dgb)과 같은 형식의 가상 파일."""
    salt, iv = os.urandom(16), os.urandom(12)
    packer = zlib.compressobj(9, zlib.DEFLATED, -15)
    body = {"format": "dg.backup/1", "created_at": "2026-11-03T04:00:00Z",
            "state": {"mode": "SOLO", "requests": requests, "events": []}, "photos": {}}
    plain = packer.compress(json.dumps(body).encode()) + packer.flush()
    key = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 600000, 32)
    return b"DGB1" + salt + iv + AESGCM(key).encrypt(iv, plain, b"DGB1")


class SoloCancelledDate(Ledger):
    def cancelled(self, number, **extra):
        return {"request_id": str(uuid.uuid4()), "receipt_no": f"DG-20261102-{number:04d}", "req_ver": 1, "name": f"단독가상{number}",
                "phone": f"0100000{9000 + number}", "address": f"가상시 가상구 단독로 {number}", "planned_date": "2026-11-05",
                "items": [], "status": "CANCELLED", "cancel_reason": "주민 취소", "versions": [],
                "received_at": "2026-11-02T01:00:00Z", **extra}

    def test_cancelled_request_gets_cancel_date_and_code(self):
        # 휴대폰은 취소할 때 cancelled_at 을 toISOString() 값으로 접수에 적는다(web/screens/stop.js). 옛 백업에는 없을 수 있다.
        dated = self.cancelled(1, updated_at="2026-11-02T01:10:00Z", cancelled_at="2026-11-03T02:03:04.567Z")
        undated = self.cancelled(2, updated_at="2026-11-02T23:10:00Z")
        results.import_solo(self.con, solo_backup([dated, undated], "solo-pass-cancel"), "solo-pass-cancel")
        saved = {r["id"]: r for r in C.rows(self.con, "SELECT id, status, cancelled_at, cancel_code, cancel_reason FROM request")}
        self.assertEqual((saved[dated["request_id"]]["cancelled_at"], saved[dated["request_id"]]["cancel_code"]),
                         ("2026-11-03T02:03:04Z", "OTHER"))
        self.assertEqual(saved[dated["request_id"]]["cancel_reason"], "주민 취소")
        self.assertEqual((saved[undated["request_id"]]["cancelled_at"], saved[undated["request_id"]]["cancel_code"]),
                         ("2026-11-02T23:10:00Z", "OTHER"), "취소 시각이 없는 옛 백업은 마지막 수정 시각을 취소일로")
        day = reports.stats(self.con, "2026-11-03", "2026-11-03", "completed")
        self.assertEqual(day["totals"]["by_status"].get("CANCELLED"), 2, "완료일(취소일) 기준 집계에 단독 취소 건이 잡혀야 함")


if __name__ == "__main__":
    unittest.main()
