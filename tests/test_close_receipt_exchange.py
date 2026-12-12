"""두 업무 PC 사이의 일일마감 확인증 교환. 개인 데이터 없이 같은 기관망 조건을 재현한다."""
import copy
from contextlib import contextmanager
import os
import tempfile
import threading
import unittest
from unittest.mock import patch

import test_peer_sync as fixture
from dgpc import area, core, peer_sync, store


DONG = "가상A동"
OTHER = "가상B동"
DAY = core.today_kst()


class CloseReceiptExchangeTests(unittest.TestCase):
    def setUp(self):
        fixture.PeerSyncTest.setUp(self)
        fixture.PeerSyncTest.pair(self)
        from dgpc import close_receipt_store, close_receipt_sync
        self.proofs = close_receipt_store
        self.wire = close_receipt_sync
        self.hq, self.dong = self.nodes
        for con, rt, _ in self.nodes:
            self.proofs.setup_schema(con)
            self.wire.setup_schema(con)
            rt.listen()
        self.origin = self.proofs.identity(self.dong[0])
        self.witness = self.proofs.identity(self.hq[0])

    def add_rounds(self, count, start=1):
        for seq in range(start, start+count):
            self.proofs.freeze(self.dong[0], DAY, seq, DONG, {}, core.now())

    def received(self, con):
        return self.proofs.receipts_for_day(con, self.origin, self.witness, DONG, DAY)

    def sync(self, initiator, recipient):
        initiator[1].sync_one(recipient[2]["node_id"])

    @contextmanager
    def sent_requests(self):
        packets = []
        original_send = peer_sync.peer_transport.send

        def record(host, port, ident, cert, query, **kwargs):
            packets.append(copy.deepcopy(query))
            return original_send(host, port, ident, cert, query, **kwargs)

        with patch.object(peer_sync.peer_transport, "send", record):
            yield packets

    def test_district_initiated_first_connection_paginates_and_acknowledges_offline_work(self):
        self.add_rounds(30)
        self.assertEqual(self.received(self.hq[0]), [])
        with patch.object(self.wire, "PAGE", 2):
            self.sync(self.dong, self.hq)
            self.assertGreater(len(self.received(self.dong[0])), 0)
            self.assertLess(len(self.received(self.dong[0])), 30)
            self.sync(self.dong, self.hq)
        self.assertEqual([r["statement"]["seq"] for r in self.received(self.dong[0])], list(range(1, 31)))
        self.assertEqual(self.received(self.hq[0]), self.received(self.dong[0]))
        self.assertEqual(self.wire.bindings(self.hq[0]), [
            {"node_id": self.dong[2]["node_id"], "ledger": self.origin, "home": DONG, "supported": True}])
        self.assertEqual(self.wire.bindings(self.dong[0]), [
            {"node_id": self.hq[2]["node_id"], "ledger": self.witness, "home": "*", "supported": True}])

    def test_hq_poll_can_deliver_receipts_and_resume_after_reply_loss(self):
        self.add_rounds(3)
        import dgpc.peer_transport as transport
        original_send = transport.send
        lost = False

        def lose_response(*args, **kwargs):
            nonlocal lost
            reply = original_send(*args, **kwargs)
            if not lost:
                lost = True
                raise ConnectionResetError("가상 응답 유실")
            return reply

        with patch.object(transport, "send", lose_response):
            with self.assertRaises(core.UserError):
                self.sync(self.hq, self.dong)
        self.sync(self.hq, self.dong)
        self.sync(self.hq, self.dong)
        self.assertEqual(len(self.received(self.hq[0])), 3)
        self.assertEqual(self.received(self.hq[0]), self.received(self.dong[0]))

    def test_narrowing_either_grant_limits_proofs_independently_of_record_sharing(self):
        self.add_rounds(2)
        peer_sync.approve(self.hq[0], {"card": self.dong[2], "scope": OTHER})
        self.sync(self.hq, self.dong)
        self.sync(self.dong, self.hq)
        self.assertEqual(self.received(self.hq[0]), [])
        self.assertEqual(self.wire.bindings(self.hq[0]), [])
        peer_sync.approve(self.hq[0], {"card": self.dong[2], "scope": DONG})
        peer_sync.approve(self.dong[0], {"card": self.hq[2], "scope": OTHER})
        self.sync(self.hq, self.dong)
        self.sync(self.dong, self.hq)
        self.assertEqual(self.received(self.hq[0]), [])
        self.assertEqual(self.wire.bindings(self.dong[0]), [])
        peer_sync.approve(self.dong[0], {"card": self.hq[2], "scope": DONG})
        self.sync(self.dong, self.hq)
        self.assertEqual(len(self.received(self.hq[0])), 2)
        peer_sync.remove(self.hq[0], self.dong[2]["node_id"])
        self.assertEqual(self.wire.bindings(self.hq[0]), [])

    def test_legacy_peer_keeps_business_sync_and_does_not_confirm_signed_work(self):
        self.add_rounds(1)
        fixture.PeerSyncTest.create(self, self.hq, DONG, "가상 기존 접수")
        def legacy_reply(host, port, identity, expected, query, **kwargs):
            query = dict(query)
            query.pop("close_proofs", None)
            reply = self.hq[1].exchange(self.dong[2]["node_id"], query)
            self.assertNotIn("close_proofs", reply)
            return reply
        with patch.object(peer_sync.peer_transport, "send", legacy_reply):
            self.sync(self.dong, self.hq)
        self.assertEqual(len(peer_sync.shared_records(self.dong[0], None, "")), 1)
        self.assertEqual(self.received(self.hq[0]), [])
        self.assertEqual(self.wire.bindings(self.dong[0]), [
            {"node_id": self.hq[2]["node_id"], "ledger": "", "home": "*", "supported": False}])
        self.sync(self.dong, self.hq)
        self.assertEqual(len(self.received(self.dong[0])), 1)

    def test_replayed_or_modified_identity_is_rejected_and_page_cursor_remains_retriable(self):
        self.add_rounds(1)
        original_send = peer_sync.peer_transport.send
        prior = {}
        def corrupt(*args, **kwargs):
            reply = original_send(*args, **kwargs)
            message = reply["close_proofs"]
            if prior:
                reply["close_proofs"] = copy.deepcopy(prior["message"])
            else:
                prior["message"] = copy.deepcopy(message)
                message["ledger"] = self.witness
            return reply
        with patch.object(peer_sync.peer_transport, "send", corrupt):
            for _ in range(2):
                with self.assertRaises(core.UserError):
                    self.sync(self.hq, self.dong)
        self.assertEqual(self.received(self.hq[0]), [])
        self.sync(self.hq, self.dong)
        self.assertEqual(len(self.received(self.dong[0])), 1)

    def test_a_new_session_checks_remote_grant_before_sending_an_offline_round(self):
        self.sync(self.dong, self.hq)
        self.add_rounds(1)
        peer_sync.approve(self.hq[0], {"card": self.dong[2], "scope": OTHER})
        with self.sent_requests() as packets:
            self.sync(self.dong, self.hq)
        for packet in packets:
            page = packet["close_proofs"]["page"]
            self.assertFalse(page and page["items"])
        self.assertEqual(self.received(self.hq[0]), [])

    def test_changed_grant_or_ledger_retracts_a_prepared_document_before_transport(self):
        self.add_rounds(1)
        db, rt, card = self.hq
        district_db, district_rt, district_card = self.dong
        with self.sent_requests() as reqs:
            self.sync(self.hq, self.dong)
        self.assertTrue(reqs)
        query = reqs[0]
        reply = district_rt.exchange(card["node_id"], query)
        self.assertTrue(reply["close_proofs"]["page"]["items"])
        self.assertTrue(district_rt.may_release(card["node_id"], query, reply))
        peer_sync.approve(district_db, {"card": card, "scope": OTHER})
        self.assertFalse(district_rt.may_release(card["node_id"], query, reply))
        self.assertEqual(self.wire.bindings(district_db), [])

    def test_two_districts_cannot_witness_each_others_rounds(self):
        self.add_rounds(1)
        db, _, card = self.hq
        peer_sync.configure(db, {"enabled": True, "scope": DONG, "host": card["host"], "port": card["port"],
                                 "label": "다른 동 PC"})
        self.sync(self.dong, self.hq)
        self.sync(self.hq, self.dong)
        self.assertEqual(self.wire.bindings(db), [])
        self.assertEqual(self.received(db), [])

    def test_prepared_witness_is_scoped_to_exact_district_after_remote_role_change(self):
        hq_db, hq_rt, hq_card = self.hq
        dong_db, _, dong_card = self.dong
        peer_sync.approve(hq_db, {"card": dong_card, "scope": "*"})
        self.add_rounds(1)
        with self.sent_requests() as packets:
            self.sync(self.dong, self.hq)
        request = packets[0]
        prepared = hq_rt.exchange(dong_card["node_id"], request)
        self.assertTrue(prepared["close_proofs"]["page"]["items"])
        self.assertTrue(hq_rt.may_release(dong_card["node_id"], request, prepared))
        peer_sync.configure(dong_db, {"enabled": True, "scope": OTHER, "host": dong_card["host"],
                                      "port": dong_card["port"], "label": "담당 동 변경"})
        self.sync(self.dong, self.hq)
        self.assertFalse(hq_rt.may_release(dong_card["node_id"], request, prepared))

    def test_old_outgoing_reply_cannot_set_a_scope_back_after_simultaneous_incoming_change(self):
        hq_db, _, hq_card = self.hq
        dong_db, _, dong_card = self.dong
        peer_sync.approve(hq_db, {"card": dong_card, "scope": "*"})
        self.sync(self.dong, self.hq)
        self.add_rounds(1)
        changed = False
        original_send = peer_sync.peer_transport.send
        def change_during_reply(host, port, ident, cert, query, **kwargs):
            nonlocal changed
            reply = original_send(host, port, ident, cert, query, **kwargs)
            if ident["node_id"] == hq_card["node_id"] and not changed:
                changed = True
                peer_sync.configure(dong_db, {"enabled": True, "scope": OTHER, "host": dong_card["host"],
                                              "port": dong_card["port"], "label": "담당 동 변경"})
                self.sync(self.dong, self.hq)
            return reply
        with patch.object(peer_sync.peer_transport, "send", change_during_reply):
            self.sync(self.hq, self.dong)
        self.assertEqual(self.wire.bindings(hq_db)[0]["home"], OTHER)
        self.assertEqual(self.received(hq_db), [])

    def test_downgraded_peer_cancels_a_prepared_signed_reply(self):
        self.add_rounds(1)
        db, rt, card = self.hq
        _, district_rt, _ = self.dong
        with self.sent_requests() as reqs:
            self.sync(self.hq, self.dong)
        query = reqs[0]
        prepared = district_rt.exchange(card["node_id"], query)
        self.assertTrue(prepared["close_proofs"]["page"]["items"])
        self.assertTrue(district_rt.may_release(card["node_id"], query, prepared))
        legacy = dict(query)
        del legacy["close_proofs"]
        self.assertNotIn("close_proofs", district_rt.exchange(card["node_id"], legacy))
        self.assertFalse(district_rt.may_release(card["node_id"], query, prepared))

    def test_different_approved_ledger_in_same_district_cannot_fetch_original_history(self):
        self.add_rounds(2)
        self.sync(self.dong, self.hq)
        self.assertEqual(len(self.received(self.hq[0])), 2)
        with tempfile.TemporaryDirectory(prefix="district-proof-other-") as temp, patch.dict(
            os.environ, {"DG_STATE": temp, "DG_DB_KEY": "synthetic-other-ledger"}
        ):
            third_db = store.connect(create=True)
            try:
                area.save_dong(third_db, {"name": DONG})
                card = peer_sync.configure(third_db, {"enabled": True, "scope": DONG, "host": "127.0.0.1",
                                           "port": fixture.free_port(), "label": "같은 동의 새 시험 장부"})["card"]
                peer_sync.approve(third_db, {"card": self.hq[2], "scope": DONG})
                peer_sync.approve(self.hq[0], {"card": card, "scope": DONG})
                runtime = peer_sync.Runtime(third_db, threading.RLock())
                try:
                    third_key = self.proofs.identity(third_db)
                    self.assertNotEqual(third_key, self.origin)
                    runtime.sync_one(self.hq[2]["node_id"])
                    self.assertEqual(self.proofs.receipts_for_day(third_db, third_key, self.witness, DONG, DAY), [])
                    self.assertEqual(self.received(third_db), [])
                finally:
                    runtime.close()
            finally:
                third_db.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
