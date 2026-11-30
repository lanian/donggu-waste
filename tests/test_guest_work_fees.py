"""미등록 수거폰의 공식 품목이 PC 미리보기와 실제 반영에서 같은 가격으로 계산된다."""
import unittest

import test_guest_work as fixtures
from dgpc import core, fees, guest_work, service


class GuestFeeTests(unittest.TestCase):
    def setUp(self):
        self.fx = fixtures.GuestWorkTests()
        self.fx.setUp()
        self.addCleanup(self.fx.tearDown)
        self.rate = next(r for r in fees.FEE_ROWS.values() if r["spec"] == "고정식 의자")
        self.official = {"name": self.rate["name"], "qty": 3, "fee_rate_id": self.rate["id"],
                         "fee_version_id": fees.FEE_TABLE["version_id"]}

    def test_mixed_intake_and_collection_preview_apply_and_reprice(self):
        f = self.fx
        f.receive_collection_stock()
        manual = {"name": "가상 미분류품", "qty": 2}
        pack = f.work_list()
        intake = f.entry("intake", name="가상 신청", phone="01000001234", address="가상 수수료 주소", dong="",
                         items=[self.official, manual])
        collection = f.entry("collection", seq=1, qty=[0], confirmed=[0], labels_checked=True, reason="현장 품목 변경",
                             additions=[{**self.official, "collected": 1}])
        body = f.file(pack, [intake, collection])
        old = f.post_ok("guest-work-preview", body)
        for row in old["rows"]:
            self.assertIn("6,000원", row["detail"])
            self.assertIn("고정식 의자", row["detail"])
        self.assertIn("단가 확인 대기", old["rows"][0]["detail"])
        self.assertNotIn("단가 확인 대기", old["rows"][1]["detail"])

        revision = fees.save_fee_draft(f.con, {"effective_from": f.day, "confirmed_by": "시험 작성자",
            "overrides": {self.rate["id"]: {"price": 2300, "reason": "가상 단가 개정"}}})
        actor = core.ACTOR.set("가상 승인자")
        try:
            fees.approve_fee_revision(f.con, revision)
        finally:
            core.ACTOR.reset(actor)
        status = f.post("guest-work-apply", {**body, "preview_token": old["preview_token"]}, f.worker_cookie)[0]
        self.assertNotEqual(status, 200)
        review = f.post_ok("guest-work-preview", body)
        for row in review["rows"]:
            self.assertIn("6,900원", row["detail"])
            self.assertIn("PC 현행 요금표", row["detail"])
        f.post_ok("guest-work-apply", {**body, "preview_token": review["preview_token"]})
        request = core.one(f.con, "SELECT id FROM request WHERE address=?", (intake["address"],))
        received = service.get_request(f.con, request["id"])["items"]
        chosen = next(i for i in received if i["fee_rate_id"])
        self.assertEqual((chosen["fee_rate_id"], chosen["unit_price"], chosen["amount"], chosen["fee_version_id"]),
                         (self.rate["id"], 2300, 6900, fees.fee_state(f.con)["version_id"]))
        self.assertIsNone(next(i for i in received if not i["fee_rate_id"])["amount"])
        added = next(i for i in service.get_request(f.con, f.req["id"])["state"]["lines"] if i["kind"] == "FIELD")
        self.assertEqual((added["name"], added["price"], added["qty_confirmed"], added["qty_collected"]),
                         (self.rate["name"], 2300, 3, 1))

    def test_unknown_or_incompatible_rate_stays_pending_and_client_price_is_rejected(self):
        con = self.fx.con
        for change in ({"fee_rate_id": "removed"}, {"fee_version_id": "other-catalog"}):
            rows, details = guest_work._items(con, [{**self.official, **change}])
            self.assertEqual(rows, [{"name": self.rate["name"], "qty": 3}])
            self.assertIn("단가 확인 대기", details[0])
        for item in ({**self.official, "unit_price": 1}, {"name": "시험", "qty": 1, "fee_rate_id": self.rate["id"]}):
            with self.assertRaises(core.UserError):
                guest_work._items(con, [item])


if __name__ == "__main__":
    unittest.main()
