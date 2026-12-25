"""별도 SQLCipher 장부와 승인된 로컬 TLS 상대에서 마감 목록·서명의 도착 순서를 검증한다."""
import copy
import datetime as dt
import unittest
from unittest.mock import patch

import test_peer_sync as fixture
from dgpc import close, close_receipt_store as proofs, close_receipt_sync as wire, core, peer_close, peer_transport


DAY = core.today_kst()
DONG = "가상A동"
OLD = (dt.date.fromisoformat(DAY) - dt.timedelta(days=90)).isoformat()
YESTERDAY = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")


class CloseReceiptFreshness(unittest.TestCase):
    def setUp(self):
        fixture.PeerSyncTest.setUp(self)
        fixture.PeerSyncTest.pair(self)
        self.hq, self.dong = self.a[0], self.b[0]
        self.hq_node, self.dong_node = self.a[2]["node_id"], self.b[2]["node_id"]
        self.a[1].listen()
        self.b[1].listen()

    def entry(self, day=DAY):
        entry, = close.day_summary(self.hq, day)["peer"]["receipt_status"]["entries"]
        return entry

    def hq_pulls(self):
        self.a[1].sync_one(self.dong_node)

    def dong_pulls(self):
        self.b[1].sync_one(self.hq_node)

    def start_day(self, day=DAY):
        close.close_day(self.dong, day)
        self.hq_pulls()
        self.dong_pulls()
        self.assertEqual(self.entry(day)["confirmed_rounds"], [1])

    def test_district_only_correction_after_a_complete_manifest(self):
        self.start_day()
        close.close_day(self.dong, DAY)
        self.dong_pulls()
        older_list = self.entry()
        self.assertEqual((older_list["local_round"], older_list["confirmed_rounds"]), (1, [1, 2]))
        self.assertEqual(older_list["missing_rounds"], [])
        self.hq_pulls()
        self.assertEqual((self.entry()["local_round"], self.entry()["state"]), (2, "CONFIRMED"))

    def test_later_witness_blocks_old_figures_for_both_close_and_approval(self):
        from dgpc import service
        self.addCleanup(core.ACTOR.reset, core.ACTOR.set("접수 담당"))
        self.start_day()
        self.hq_pulls()
        close.close_day(self.hq, DAY)
        service.create_request(self.dong, {"name": "가상", "phone": "01000000000", "address": "가상로 1",
                                           "dong": DONG, "planned_date": DAY, "items": [{"name": "시험", "qty": 1}]})
        self.assertEqual(len(close.close_day(self.dong, DAY)["carried"]), 1)
        self.dong_pulls()
        core.ACTOR.set("팀장")
        for fn in (close.close_day, close.approve_close):
            with self.subTest(fn=fn.__name__), self.assertRaisesRegex(core.UserError, "집계 수신 중"):
                fn(self.hq, DAY)
        data = close.day_summary(self.hq, DAY)
        self.assertEqual([(c["seq"], c["status"]) for c in data["closes"]], [(1, "RECORDED")])
        self.assertEqual(self.entry()["state"], "AWAITING_FIGURES")
        self.assertIn("2회차", data["peer"]["blockers"][0]["reason"])
        self.hq_pulls()
        peer = close.day_summary(self.hq, DAY)["peer"]
        self.assertFalse(peer["blockers"])
        self.assertEqual(peer["combined"]["carried"], 1)
        with self.assertRaisesRegex(core.UserError, "다시 기록"):
            close.approve_close(self.hq, DAY)
        core.ACTOR.set("접수 담당")
        self.assertEqual(close.close_day(self.hq, DAY)["seq"], 2)
        core.ACTOR.set("팀장")
        self.assertEqual(close.approve_close(self.hq, DAY)["status"], "APPROVED")

    def test_office_that_went_off_after_a_newer_signed_round_can_only_be_passed_with_a_reason(self):
        """확인증은 2회차까지 왔는데 숫자는 1회차까지만 받고 동 PC가 꺼지면 최종 숫자가 아니다. 사유로는 넘어갈 수 있어야 한다."""
        self.start_day()
        self.hq_pulls()
        close.close_day(self.dong, DAY)
        self.dong_pulls()
        self.hq.execute("UPDATE peer_partner SET state='WAITING',message=?,last_ok=? WHERE node_id=?", (
            peer_close.NO_ANSWER, (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=11)).strftime("%Y-%m-%dT%H:%M:%SZ"), self.dong_node))
        source, = close.day_summary(self.hq, DAY)["peer"]["sources"]
        self.assertEqual((source["status"], source["away"]), ("WAITING", False))
        with self.assertRaisesRegex(core.UserError, "사유를 적고"):
            close.close_day(self.hq, DAY)
        done = close.close_day(self.hq, DAY, unchecked_reason="가상 동 PC 고장", unchecked_nodes=[self.dong_node])
        self.assertEqual(done["unchecked"]["reason"], "가상 동 PC 고장")

    def test_empty_manifest_cannot_finalize_a_newly_signed_round_or_affect_other_days(self):
        self.hq_pulls()
        close.close_day(self.dong, DAY)
        self.dong_pulls()
        with self.assertRaisesRegex(core.UserError, "집계 수신 중"):
            close.close_day(self.hq, DAY)
        other = (dt.date.fromisoformat(DAY) - dt.timedelta(days=1)).isoformat()
        self.assertFalse(close.day_summary(self.hq, other)["peer"]["blockers"])
        self.hq_pulls()
        self.assertEqual(close.close_day(self.hq, DAY)["seq"], 1)

    def test_confirmed_latest_round_with_different_totals_requires_reconciliation(self):
        self.start_day()
        self.hq_pulls()
        self.hq.execute("""UPDATE peer_close_day SET closed_at=? WHERE peer_id=? AND work_date=?""",
                        (YESTERDAY, self.dong_node, DAY))
        self.assertEqual(self.entry()["conflict_rounds"], [1])
        with self.assertRaisesRegex(core.UserError, "불일치"):
            close.close_day(self.hq, DAY)

    def test_first_receipt_after_an_empty_window_and_incomplete_or_duplicate_list(self):
        with patch.object(peer_close, "now", return_value=YESTERDAY):
            empty = peer_close.outbound(self.dong, DONG)
            self.hq_pulls()
        self.assertFalse(self.entry()["confirmed_rounds"])
        close.close_day(self.dong, DAY)
        self.dong_pulls()
        current = peer_close.outbound(self.dong, DONG)
        for listing, complete in [(empty, True), (empty, False), (empty, True), (current, False), (empty, True)]:
            peer_close.ingest(self.hq, self.dong_node, listing, complete=complete, scope=DONG)
            entry = self.entry()
            self.assertEqual((entry["local_round"], entry["confirmed_rounds"], entry["missing_rounds"]),
                             (0, [1], []))
        self.hq_pulls()
        self.assertEqual(self.entry()["state"], "CONFIRMED")

    def test_fresh_empty_window_can_establish_loss_of_a_previously_witnessed_day(self):
        before_close = peer_close.outbound(self.dong, "*")
        self.start_day()
        # 복원 후 재승인 시 이전 통신 세대의 목록은 비워진다. 본청에 보관된 원본 회차는 남아 있다.
        peer_close.clear_peer(self.hq, self.dong_node)
        self.assertFalse(self.entry()["missing_rounds"])
        peer_close.ingest(self.hq, self.dong_node, before_close, complete=False, scope="*")
        self.assertFalse(self.entry()["missing_rounds"])
        peer_close.ingest(self.hq, self.dong_node, before_close, complete=True, scope="*")
        entry = self.entry()
        self.assertEqual((entry["local_round"], entry["confirmed_rounds"], entry["missing_rounds"]), (0, [1], [1]))

    def test_upgrade_keeps_the_last_completed_legacy_manifest_when_partial_pages_repeat(self):
        with patch.object(peer_close, "now", return_value=YESTERDAY):
            previous = peer_close.outbound(self.dong, "*")
            self.hq_pulls()
        with core.tx(self.hq):
            # 0.14.70에서 이 목록을 이미 받은 상태의 표 구조로 M22를 실행한다.
            self.hq.execute("ALTER TABLE peer_close_source DROP COLUMN receipt_mark")
            self.hq.execute("ALTER TABLE peer_close_source DROP COLUMN receipt_through")
            self.hq.execute("ALTER TABLE peer_close_day DROP COLUMN receipt_through")
            wire.setup_schema(self.hq)
            wire.setup_schema(self.hq)
        completed, reference, through = self.hq.execute("SELECT complete_mark,receipt_mark,receipt_through "
                                                         "FROM peer_close_source WHERE peer_id=?", (self.dong_node,)).fetchone()
        self.assertTrue(completed)
        self.assertEqual((reference, through), (completed, 0))
        close.close_day(self.dong, DAY)
        self.dong_pulls()
        for complete in (False, True):
            peer_close.ingest(self.hq, self.dong_node, previous, complete=complete, scope="*")
        self.assertEqual((self.entry()["confirmed_rounds"], self.entry()["missing_rounds"]), ([1], []))

    def test_receipt_arriving_while_an_earlier_list_is_in_flight(self):
        with patch.object(peer_close, "now", return_value=YESTERDAY):
            self.start_day()
        original_send = peer_transport.send
        original_ingest = peer_close.ingest
        interleaved = []
        snapshots = []

        def concurrent_send(host, port, local, *args, **kwargs):
            reply = original_send(host, port, local, *args, **kwargs)
            if local["node_id"] == self.hq_node and not interleaved:
                interleaved.append(True)
                close.close_day(self.dong, DAY)
                self.dong_pulls()
            return reply

        def ingest(con, *args, **kwargs):
            result = original_ingest(con, *args, **kwargs)
            if con is self.hq:
                snapshots.append(self.entry())
            return result

        with patch.object(peer_transport, "send", side_effect=concurrent_send), patch.object(peer_close, "ingest", side_effect=ingest):
            self.hq_pulls()
        self.assertTrue(interleaved and snapshots)
        first = snapshots[0]
        self.assertEqual((first["local_round"], first["confirmed_rounds"], first["missing_rounds"]), (1, [1, 2], []))

    def test_an_older_historical_fill_cannot_use_receipts_from_a_later_exchange(self):
        self.start_day(OLD)
        listing = peer_close.outbound(self.dong, DONG, want=[OLD])
        # 새 기준 목록은 이 과거 날짜를 포함하지 않는다. 앞선 같은 원본 상태의 별도 날짜 조회는 나중에 도착한다.
        baseline = copy.deepcopy(listing)
        listing["source"]["at"] = YESTERDAY
        baseline["days"] = [d for d in baseline["days"] if d["work_date"] != OLD]
        peer_close.clear_peer(self.hq, self.dong_node)
        peer_close.ingest(self.hq, self.dong_node, baseline, complete=True, scope=DONG)
        close.close_day(self.dong, OLD)
        self.dong_pulls()
        peer_close.ingest(self.hq, self.dong_node, listing, complete=True, scope=DONG)
        result = self.entry(OLD)
        self.assertEqual((result["local_round"], result["confirmed_rounds"], result["missing_rounds"]), (1, [1, 2], []))

    def test_confirmed_inventory_gap_distinguishes_prior_and_late_receipts(self):
        self.start_day()
        for _ in range(3):
            close.close_day(self.dong, DAY)
        origin = proofs.identity(self.dong)
        docs = {s["seq"]: s for s in proofs.statements_for_day(self.dong, origin, DONG, DAY)}
        for n in (3, 4):
            proofs.witness(self.hq, docs[n], origin, DONG)
        # 2·3회차가 없는 복원본. 원본 2회차 사본은 이 목록보다 뒤늦게 도착한다.
        listing = peer_close.outbound(self.dong, DONG)
        day, = [d for d in listing["days"] if d["work_date"] == DAY]
        day["receipt_inventory"] = {"from": 1, "ranges": [[1, 1], [4, 4]]}
        peer_close.ingest(self.hq, self.dong_node, listing, complete=True, scope=DONG)
        proofs.witness(self.hq, docs[2], origin, DONG)
        result = self.entry()
        self.assertEqual((result["confirmed_rounds"], result["missing_rounds"]), ([1, 2, 3, 4], [3]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
