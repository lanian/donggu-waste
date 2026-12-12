"""서로 다른 시점으로 복원된 두 업무 PC의 확인증 교환을 합성 장부로 확인한다."""
import copy
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

import test_peer_sync as fixture
from dgpc import close, close_receipt_store as proof, close_receipt_sync as wire, core, peer_sync, store


DONG = "가상A동"
OTHER = "가상B동"
DAY = core.today_kst()
ARCHIVE_PASSWORD = "synthetic-dual-backup"


class CloseReceiptRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="dg-rounds-recovery-")))
        fixture.PeerSyncTest.setUp(self)
        self.hq, self.district = self.a, self.b
        self.origin = proof.identity(self.district[0])
        self.witness = proof.identity(self.hq[0])

    def exchange(self, hq, district):
        for _ in range(2):
            district[1].sync_one(hq[2]["node_id"])
            hq[1].sync_one(district[2]["node_id"])

    def approve(self, hq, district):
        peer_sync.approve(hq[0], {"card": district[2], "scope": DONG})
        peer_sync.approve(district[0], {"card": hq[2], "scope": DONG})

    def restore(self, name, archive, scope):
        env = {"DG_STATE": str(self.folder / name), "DG_DB_KEY": "synthetic-restored-workplace",
               "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring"}
        with patch.dict(os.environ, env):
            store.restore_from(archive, ARCHIVE_PASSWORD)
            con = store.connect()
        self.addCleanup(con.close)
        card = peer_sync.configure(con, {"enabled": True, "scope": scope, "label": name,
                                         "host": "127.0.0.1", "port": fixture.free_port()})["card"]
        runtime = peer_sync.Runtime(con, threading.RLock(), interval=90)
        self.addCleanup(runtime.close)
        runtime.listen()
        return con, runtime, card

    def receipts(self, con):
        return proof.receipts_for_day(con, self.origin, self.witness, DONG, DAY)

    def test_both_restores_recover_the_same_old_receipt_without_recreating_work(self):
        hq, district = self.hq, self.district
        self.approve(hq, district)
        hq[1].listen()
        district[1].listen()
        close.close_day(district[0], DAY)
        self.exchange(hq, district)
        district_archive = store.backup_to(district[0], self.folder / "district.dgbak", ARCHIVE_PASSWORD)
        hq_archive = store.backup_to(hq[0], self.folder / "hq.dgbak", ARCHIVE_PASSWORD)
        close.close_day(district[0], DAY)
        self.exchange(hq, district)
        original_receipt = self.receipts(hq[0])[-1]
        district[1].close()
        peer_sync.remove(hq[0], district[2]["node_id"])
        district = self.restore("restored district", district_archive, DONG)
        self.approve(hq, district)
        self.exchange(hq, district)
        self.assertEqual(close.close_day(district[0], DAY)["seq"], 3)
        self.exchange(hq, district)
        self.assertEqual(self.receipts(district[0])[1], original_receipt)
        hq[1].close()
        peer_sync.remove(district[0], hq[2]["node_id"])
        hq = self.restore("restored hq", hq_archive, "*")
        self.approve(hq, district)
        self.exchange(hq, district)
        for con in (hq[0], district[0]):
            self.assertEqual([r["statement"]["seq"] for r in self.receipts(con)], [1, 2, 3])
            self.assertEqual(self.receipts(con)[1], original_receipt)
            self.assertEqual(close.day_summary(con, DAY)["peer"]["receipt_status"]["entries"][0]["missing_rounds"], [2])
        self.assertEqual([n for n, in district[0].execute("SELECT seq FROM day_close_log ORDER BY seq")], [1, 3])
        self.assertEqual(hq[0].execute("SELECT COUNT(*) FROM day_close_log").fetchone()[0], 0)

    def signed(self, seq, dong=DONG, total=1):
        # 복원에서 원본이 사라져도 장부 키와 해당 회차의 진짜 이중 서명은 남을 수 있다.
        fields = {"origin": self.origin, "dong": dong, "work_date": DAY, "seq": seq, "closed_at": core.now(),
                  "digest": proof.summary_digest(dong, {dong: {"total": total}})}
        return {**fields, "sig": proof.sign(self.district[0], "statement", fields)}

    def test_returned_receipts_follow_existing_cursor_and_only_the_signing_hq_can_receive_them(self):
        district, hq = self.district[0], self.hq[0]
        first = proof.freeze(district, DAY, 1, DONG, {}, core.now())
        role = {"scope": DONG}
        first_page = wire._documents(district, role, self.witness, DONG, 0, 1)
        self.assertEqual([d for _, d in first_page], [first])
        cursor = first_page[-1][0]
        missing = self.signed(2)
        certificate = proof.witness(hq, missing, self.origin, DONG)
        proof.accept(district, certificate, self.witness, DONG)
        proof.accept(district, certificate, self.witness, DONG)
        next_original = proof.freeze(district, DAY, 3, DONG, {}, core.now())
        page = wire._documents(district, role, self.witness, DONG, cursor, 1)
        self.assertEqual([doc for _, doc in page], [certificate])
        self.assertGreater(page[0][0], cursor)
        path = district.execute("PRAGMA database_list").fetchone()[2]
        with patch.dict(os.environ, DG_STATE=str(Path(path).parent), DG_DB_KEY="synthetic-peer-sync-test"):
            reopened = store.connect()
        try:
            self.assertEqual(wire._documents(reopened, role, self.witness, DONG, cursor, 1), page)
        finally:
            reopened.close()
        later = wire._documents(district, role, self.witness, DONG, page[0][0], 1)
        self.assertEqual([doc for _, doc in later], [next_original])
        self.assertGreater(later[0][0], page[0][0])
        self.assertEqual(wire._documents(district, role, self.witness, DONG, later[0][0], 8), [])
        self.assertEqual([doc for _, doc in wire._documents(district, role, "a"*64, DONG, cursor, 8)], [next_original])
        self.assertEqual(wire._documents(district, role, self.witness, OTHER, 0, 8), [])
        # 이미 동에 있는 원본과 일치하는 확인증은 같은 페이지에 다시 실리지 않는다.
        matching = proof.witness(hq, next_original, self.origin, DONG)
        proof.accept(district, matching, self.witness, DONG)
        self.assertEqual(wire._documents(district, role, self.witness, DONG, later[0][0], 8), [])

    def test_releasing_a_prepared_page_checks_both_ledgers_and_dong(self):
        district = self.district[0]
        self.approve(self.hq, self.district)
        self.hq[1].listen()
        self.district[1].listen()
        self.exchange(self.hq, self.district)
        src = self.district[2]["node_id"]
        dst = self.hq[2]["node_id"]
        receipt = proof.witness(self.hq[0], self.signed(1), self.origin, DONG)
        proof.accept(district, receipt, self.witness, DONG)
        local = peer_sync._local(district)
        peer = core.one(district, "SELECT * FROM peer_partner WHERE node_id=?", (dst,))
        message, _ = wire.prepare_request(district, local, peer, probe=False)
        self.assertEqual((message["src"], message["dst"]), (src, dst))
        self.assertEqual([doc for _, doc in message["page"]["items"]], [receipt])
        self.assertTrue(wire.may_send(district, local, peer, message))
        for container, key, value in (("receipt", "witness", "a"*64), ("statement", "origin", "b"*64),
                                      ("statement", "dong", OTHER)):
            other_page = copy.deepcopy(message)
            doc = other_page["page"]["items"][0][1]
            (doc if container == "receipt" else doc["statement"])[key] = value
            self.assertFalse(wire.may_send(district, local, peer, other_page))

    def test_hq_checks_both_signatures_and_keeps_both_authentic_forks(self):
        from dgpc import close_receipt_recovery as recovery
        hq = self.hq[0]
        original = self.signed(1)
        canonical = proof.witness(hq, original, self.origin, DONG)
        fork = self.signed(1, total=2)
        fields = {"statement": fork, "witness": self.witness}
        alternative = {**fields, "sig": proof.sign(hq, "receipt", fields)}
        for invalid in (
            {**alternative, "sig": "0"*128},
            {**alternative, "statement": {**fork, "sig": "0"*128}},
            {**alternative, "witness": self.origin},
        ):
            with self.assertRaises(ValueError):
                recovery.restore_issued(hq, invalid, self.origin, DONG)
        for origin, scope in ((self.witness, DONG), (self.origin, OTHER)):
            with self.assertRaises(ValueError):
                recovery.restore_issued(hq, alternative, origin, scope)
        self.assertEqual(self.receipts(hq), [canonical])
        recovery.restore_issued(hq, alternative, self.origin, DONG)
        recovery.restore_issued(hq, alternative, self.origin, DONG)
        self.assertEqual(self.receipts(hq), [canonical, alternative])
        self.assertEqual(proof.witness_conflicts_for_day(hq, self.origin, DONG, DAY), [1])
        self.assertEqual([doc for _, doc in wire._documents(hq, {"scope": "*"}, self.origin, DONG, 0, 8)],
                         [canonical, alternative])
        self.assertEqual(wire._documents(hq, {"scope": "*"}, "a"*64, DONG, 0, 8), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
