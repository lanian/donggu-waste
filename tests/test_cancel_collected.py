"""이미 수거한 접수(수거 완료·일부 수거)의 취소는 운영 관리자만. 임시 암호화 장부와 가상 주민만 쓴다.

수거한 접수를 취소하면 납부 전액이 '환불 필요'가 되고 통계의 완료가 취소로 바뀐다. 접수 담당자·동 담당자가 실수로
할 수 없게 하고, 잘못 들어온 수거 결과를 바로잡을 길은 운영 관리자에게 남긴다. 한 건 취소·일괄 취소·동 업무 취소가
모두 같은 규칙을 따라야 한다.
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "pc"))
from dgpc import area, assign, core as C, devices, dong_work, intake, numbered_labels as NL, payments, pc_collection, store, users  # noqa: E402
from dgpc.derive import payment_status  # noqa: E402
from dgpc.fees import FEE_ROWS  # noqa: E402

DONG = "가상취소동"
DAY, REVISIT = "2026-06-10", "2026-06-11"
PASSWORD = "Virtual-Pass-2026!"


class CancelCollected(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="dg-cancel-")
        self.old_env = {k: os.environ.get(k) for k in ("DG_STATE", "DG_OUT", "DG_DB_KEY")}
        os.environ.update(DG_STATE=self.directory.name, DG_OUT=str(Path(self.directory.name) / "out"),
                          DG_DB_KEY="test-db-key-not-for-production")
        self.con = store.connect(create=True)
        self.actor = C.ACTOR.set("cancel_fixture")
        self.dong_id = area.save_dong(self.con, {"name": DONG})
        NL.receive_range(self.con, "0001", "0060", dong_id=self.dong_id, received_on="2026-05-01")
        self.fee = next(r["id"] for r in FEE_ROWS.values() if r["status"] == "CONFIRMED")
        users.create_user(self.con, "virtual.admin", "가상 관리자", "ADMIN", PASSWORD)
        users.create_user(self.con, "virtual.intake", "가상 접수", "INTAKE", PASSWORD)
        users.create_user(self.con, "virtual.dong", "가상 동 담당", "DONG", PASSWORD, dong_ids=[self.dong_id])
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

    def request(self, collected=None):
        """전액 납부한 가상 접수(품목 3개). collected를 주면 PC 수거 입력으로 그만큼 수거한 결과를 남긴다."""
        self.people += 1
        rid = intake.create_request(self.con, {
            "name": f"가상주민{self.people}", "phone": f"0100000{self.people:04d}", "address": f"가상로 {self.people}",
            "planned_date": DAY, "dong": DONG, "items": [{"fee_rate_id": self.fee, "qty": 3}]})["id"]
        payments.add_payment(self.con, rid, {"amount": payment_status(self.con, rid)["levied"], "method": "현장 카드", "paid_on": DAY})
        if collected is not None:
            current = intake.get_request(self.con, rid)
            pc_collection.save(self.con, rid, {
                "req_ver": current["req_ver"], "basis": current["collection"]["basis"], "labels_checked": True,
                "collected_on": DAY, "reason": "가상 현장 확인", "client_req_id": str(uuid.uuid4()),
                "items": [{"line_id": line["line_id"], "qty": collected} for line in current["collection"]["lines"]]})
        return rid

    def status(self, rid):
        return C.one(self.con, "SELECT status FROM request WHERE id=?", (rid,))["status"]

    def as_user(self, username):
        token = C.ACTOR.set(username)
        self.addCleanup(C.ACTOR.reset, token)

    def test_intake_staff_cannot_cancel_done_or_partial_request(self):
        done, partial = self.request(3), self.request(1)
        self.assertEqual((self.status(done), self.status(partial)), ("DONE", "PARTIAL"))
        self.as_user("virtual.intake")
        for rid, was in ((done, "DONE"), (partial, "PARTIAL")):
            with self.assertRaises(C.UserError) as caught:
                intake.cancel_request(self.con, rid, "가상 사유", "OTHER")
            self.assertIn("운영 관리자", str(caught.exception))
            self.assertEqual(self.status(rid), was)
            self.assertNotEqual(payment_status(self.con, rid)["status"], "REFUND_NEEDED")

    def test_admin_can_cancel_collected_request_and_refund_becomes_needed(self):
        done = self.request(3)
        self.as_user("virtual.admin")
        result = intake.cancel_request(self.con, done, "결과가 다른 접수에 잘못 들어옴", "OTHER")
        self.assertTrue(result["refund_needed"])
        self.assertEqual(self.status(done), "CANCELLED")
        self.assertEqual(payment_status(self.con, done)["status"], "REFUND_NEEDED")

    def test_requests_without_collection_stay_cancellable_by_intake_staff(self):
        waiting, missed = self.request(), self.request(0)
        self.assertEqual((self.status(waiting), self.status(missed)), ("RECEIVED", "NOT_COLLECTED"))
        self.as_user("virtual.intake")
        for rid in (waiting, missed):
            intake.cancel_request(self.con, rid, "주민 요청", "RESIDENT")
            self.assertEqual(self.status(rid), "CANCELLED")

    def test_bulk_cancel_changes_nothing_when_a_collected_request_is_selected(self):
        waiting, done = self.request(), self.request(3)
        self.as_user("virtual.intake")
        with self.assertRaises(C.UserError) as caught:
            intake.cancel_requests(self.con, [waiting, done], "RESIDENT", "주민 요청")
        self.assertIn("1건", str(caught.exception))
        self.assertEqual((self.status(waiting), self.status(done)), ("RECEIVED", "DONE"))
        self.as_user("virtual.admin")
        self.assertEqual(intake.cancel_requests(self.con, [waiting, done], "RESIDENT", "주민 요청")["cancelled"], 2)

    def test_partial_request_assigned_again_for_a_revisit_is_still_collected(self):
        """일부 수거 뒤 재방문으로 다시 배정하면 상태는 '배정'이지만 수거한 물건은 그대로다. 상태 이름만 보고 풀어 주면 안 된다."""
        partial, also = self.request(1), self.request(1)
        crew = devices.save_crew(self.con, {"name": "가상 재방문팀"})
        assign.confirm_plan(self.con, REVISIT, {crew: [{"request_id": partial}, {"request_id": also}]})
        self.assertEqual((self.status(partial), self.status(also)), ("ASSIGNED", "ASSIGNED"))
        self.as_user("virtual.intake")
        with self.assertRaises(C.UserError) as caught:
            intake.cancel_request(self.con, partial, "가상 사유", "OTHER")
        self.assertIn("운영 관리자", str(caught.exception))
        with self.assertRaises(C.UserError) as caught:
            intake.cancel_requests(self.con, [partial, also], "OTHER", "가상 사유")
        self.assertIn("2건", str(caught.exception))
        self.assertEqual((self.status(partial), self.status(also)), ("ASSIGNED", "ASSIGNED"))
        self.assertTrue(any(line["qty_collected"] > 0 for line in intake.get_request(self.con, partial)["state"]["lines"]),
                        "화면도 수거 수량으로 같은 판단을 한다")
        self.as_user("virtual.admin")
        self.assertTrue(intake.cancel_request(self.con, partial, "결과가 잘못 들어옴", "OTHER")["refund_needed"])

    def test_dong_staff_cannot_cancel_collected_request(self):
        done = self.request(3)
        user = C.one(self.con, "SELECT * FROM app_user WHERE username='virtual.dong'")
        self.as_user("virtual.dong")
        with self.assertRaises(C.UserError):
            dong_work.cancel(self.con, user, done, {"code": "OTHER", "reason": "가상 사유"})
        self.assertEqual(self.status(done), "DONE")


if __name__ == "__main__":
    unittest.main()
