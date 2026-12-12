"""합성 암호화 장부에서 마감 원본·본청 서명·복원 후 증거를 확인한다."""
import json
from pathlib import Path
import secrets
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pc"))
from dgpc import store
from dgpc.core import tx

DAY = "2026-10-23"
STAMP = "2026-10-23T10:15:22Z"
DONG = "가상A동"
OTHER = "가상B동"


class CloseReceiptStoreTests(unittest.TestCase):
    def setUp(self):
        import importlib.util
        self.assertIsNotNone(importlib.util.find_spec("dgpc.close_receipt_store"), "마감 확인증 저장 계층이 필요합니다.")
        from dgpc import close_receipt_store
        self.mod = close_receipt_store
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.dong = self.ledger("dong")
        self.hq = self.ledger("hq")

    def ledger(self, name):
        con = store.dbapi.connect(str(self.folder / (name + ".db")), isolation_level=None)
        con.execute("PRAGMA key = 'synthetic-receipt-store-test'")
        self.addCleanup(con.close)
        self.mod.setup_schema(con)
        return con

    def freeze(self, seq=1, paid=1000, con=None, office=DONG, date=DAY):
        return self.mod.freeze(con or self.dong, date, seq, office, {office: {"paid": paid}}, STAMP)

    def issue(self, statement):
        return self.mod.witness(self.hq, statement, self.mod.identity(self.dong), DONG)

    def test_key_survives_backup_and_signatures_have_distinct_domains(self):
        self.assertTrue(self.dong.execute("PRAGMA cipher_version").fetchone()[0])
        pub = self.mod.identity(self.dong)
        self.assertRegex(pub, "^[0-9a-f]{64}$")
        self.assertNotEqual(pub, self.mod.identity(self.hq))
        data = {"b": ["동", 3], "a": 1}
        sig = self.mod.sign(self.dong, "peer-offer", data)
        self.assertTrue(self.mod.verify(pub, "peer-offer", {"a": 1, "b": ["동", 3]}, sig))
        self.assertFalse(self.mod.verify(pub, "peer-answer", data, sig))
        self.assertFalse(self.mod.verify(pub, "peer-offer", {"b": ["동", 4], "a": 1}, sig))
        self.assertFalse(self.mod.verify(self.mod.identity(self.hq), "peer-offer", data, sig))
        self.mod.setup_schema(self.dong)
        shutil.copyfile(self.folder / "dong.db", self.folder / "backup.db")
        restored = self.ledger("backup")
        self.assertEqual(pub, self.mod.identity(restored))
        self.assertEqual(sig, self.mod.sign(restored, "peer-offer", data))
        self.assertNotIn(b"SQLite format", (self.folder / "backup.db").read_bytes()[:16])

    def test_old_ledger_and_its_pre_upgrade_backup_derive_same_separate_receipt_key(self):
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        seed = secrets.token_bytes(32)
        keys = []
        for name, original in (("before-upgrade", seed), ("before-upgrade-copy", seed), ("unrelated", secrets.token_bytes(32))):
            con = store.dbapi.connect(str(self.folder / (name + ".db")), isolation_level=None)
            self.addCleanup(con.close)
            con.execute("PRAGMA key = 'synthetic-master-test'")
            con.execute("CREATE TABLE peer_record_seed(id INTEGER PRIMARY KEY, secret BLOB)")
            con.execute("INSERT INTO peer_record_seed VALUES(1,?)", (original,))
            self.mod.setup_schema(con)
            keys.append(self.mod.identity(con))
            self.assertEqual(con.execute("SELECT secret FROM peer_record_seed").fetchone()[0], original)
        self.assertEqual(keys[0], keys[1])
        self.assertNotEqual(keys[0], keys[2])
        self.assertNotEqual(keys[0], Ed25519PrivateKey.from_private_bytes(seed).public_key().public_bytes_raw().hex())

    def test_repeat_freeze_and_issue_return_identical_evidence_and_only_numeric_digest(self):
        role = self.mod.identity(self.dong)
        statement = self.freeze()
        self.assertEqual(set(statement), {"origin", "dong", "work_date", "seq", "closed_at", "digest", "sig"})
        self.assertEqual(statement["origin"], role)
        self.assertRegex(statement["digest"], "^[0-9a-f]{64}$")
        extra_private = {DONG: {"paid": 1000, "memo": "주민 개인정보"}, OTHER: {"paid": 300}}
        self.assertEqual(statement, self.mod.freeze(self.dong, DAY, 1, DONG, extra_private, STAMP))
        with self.assertRaises(ValueError):
            self.freeze(seq=1, paid=1010)
        receipt = self.issue(statement)
        self.assertEqual(set(receipt), {"statement", "witness", "sig"})
        self.assertEqual(receipt, self.issue(statement))
        for _ in range(2):
            self.mod.accept(self.dong, receipt, self.mod.identity(self.hq), DONG)
        self.assertEqual([receipt], self.mod.receipts_for_day(self.dong, role, receipt["witness"], DONG, DAY))
        self.assertEqual([(1, receipt)], self.mod.witness_page(self.hq, role, DONG, 0, 10))
        self.assertEqual([], self.mod.witness_page(self.dong, role, DONG, 0, 10))
        self.assertNotIn("주민", json.dumps(receipt, ensure_ascii=False))

    def test_reviewed_transfers_change_digest_and_do_not_expose_source_marks(self):
        figures = {DONG: {"paid": 1000}}
        reviewed = {"11223344": "a"*64, "55667788": "b"*64}
        reordered = dict(reversed(list(reviewed.items())))
        with_marks = self.mod.summary_digest(DONG, figures, reviewed)
        self.assertEqual(with_marks, self.mod.summary_digest(DONG, figures, reordered))
        self.assertNotEqual(with_marks, self.mod.summary_digest(DONG, figures))
        self.assertNotEqual(with_marks, self.mod.summary_digest(DONG, figures, {**reviewed, "11223344": "c"*64}))
        statement = self.mod.freeze(self.dong, DAY, 1, DONG, figures, STAMP, reviewed=reviewed)
        self.assertEqual(with_marks, statement["digest"])
        self.assertNotIn("11223344", json.dumps(self.issue(statement)))
        self.assertNotIn("a"*64, json.dumps(self.issue(statement)))
        for invalid in ({"가상 이름": "a"*64}, {"11223344": {"name":"가상"}}, [], {"11223344":"12"}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.mod.summary_digest(DONG, figures, invalid)

    def test_received_backup_proof_does_not_invent_missing_round_or_sign_over_existing_round(self):
        first = self.freeze()
        self.issue(first)
        shutil.copyfile(self.folder / "dong.db", self.folder / "backup.db")
        shutil.copyfile(self.folder / "dong.db", self.folder / "other-copy.db")
        fork = self.ledger("backup")
        original = self.freeze(seq=2, paid=200)
        receipt = self.issue(original)
        self.mod.accept(fork, receipt, self.mod.identity(self.hq), DONG)
        origin = self.mod.identity(fork)
        self.assertEqual([first], self.mod.statements_for_day(fork, origin, DONG, DAY))
        self.assertEqual(2, self.mod.next_floor(fork, DAY, DONG))
        with self.assertRaises(ValueError):
            self.freeze(seq=2, paid=333, con=fork)
        older_copy = self.ledger("other-copy")
        different = self.freeze(seq=2, paid=333, con=older_copy)
        self.assertNotEqual(different["digest"], receipt["statement"]["digest"])
        with self.assertRaises(ValueError):
            self.issue({**different, "digest": "e" * 64})
        self.assertEqual([], self.mod.witness_conflicts_for_day(self.hq, origin, DONG, DAY))
        self.assertEqual(receipt, self.issue(different))
        self.assertEqual([2], self.mod.witness_conflicts_for_day(self.hq, origin, DONG, DAY))
        self.assertEqual([], self.mod.witness_conflicts_for_day(self.hq, origin, OTHER, DAY))
        self.mod.accept(older_copy, receipt, self.mod.identity(self.hq), DONG)
        self.assertEqual([first, different], self.mod.statements_for_day(older_copy, origin, DONG, DAY))
        self.assertEqual([receipt], self.mod.receipts_for_day(older_copy, origin, receipt["witness"], DONG, DAY))
        self.assertEqual([], self.mod.statements_for_day(self.hq, origin, DONG, DAY))

    def test_rejects_cross_scope_origin_witness_and_malformed_fields_before_persistence(self):
        s = self.freeze()
        first = self.issue(s)
        pub, witness = s["origin"], first["witness"]
        for key, bad in (("seq", True), ("seq", 0), ("seq", 2**60), ("work_date", "2026-02-31"),
                         ("closed_at", "2026-10-23T77:00:00Z"), ("sig", "f" * 128),
                         ("digest", "x" * 64), ("memo", "가상 메모")):
            with self.subTest(key=key, bad=bad), self.assertRaises(ValueError):
                fields = {k: v for k, v in s.items() if k != "sig"}
                fields[key] = bad
                if key != "sig":
                    fields["sig"] = self.mod.sign(self.dong, "statement", fields)
                self.mod.witness(self.hq, fields, pub, DONG)
        for origin, scope in ((witness, DONG), (pub, OTHER), (pub, "*")):
            with self.assertRaises(ValueError):
                self.mod.witness(self.hq, s, origin, scope)
        for changed in ({**first, "witness": pub}, {**first, "sig": "f"*128},
                        {**first, "extra": "가상"}, {**first, "statement": {**s, "seq": 2}}):
            with self.assertRaises(ValueError):
                self.mod.accept(self.dong, changed, witness, DONG)
        with self.assertRaises(ValueError):
            self.mod.accept(self.dong, first, pub, DONG)
        with self.assertRaises(ValueError):
            self.mod.accept(self.dong, first, witness, OTHER)
        other_ledger = self.ledger("other-district")
        with self.assertRaises(ValueError):
            self.mod.accept(other_ledger, first, witness, DONG)
        self.assertEqual([], self.mod.receipts_for_day(self.dong, pub, witness, DONG, DAY))

    def test_identical_origin_and_witness_backups_can_report_two_authentic_forks(self):
        for label in ("dong", "hq"):
            shutil.copyfile(self.folder / (label + ".db"), self.folder / (label + "-copy.db"))
        restored_dong = self.ledger("dong-copy")
        restored_hq = self.ledger("hq-copy")
        original = self.freeze(paid=100)
        alternative = self.freeze(paid=200, con=restored_dong)
        r1 = self.issue(original)
        r2 = self.mod.witness(restored_hq, alternative, alternative["origin"], DONG)
        self.assertEqual(r1["witness"], r2["witness"])
        self.assertNotEqual(r1["sig"], r2["sig"])
        for r in (r1, r2, r1):
            self.mod.accept(restored_dong, r, r1["witness"], DONG)
        self.assertEqual([r1, r2], self.mod.receipts_for_day(restored_dong, original["origin"], r1["witness"], DONG, DAY))
        self.assertEqual([alternative], self.mod.statements_for_day(restored_dong, original["origin"], DONG, DAY))

    def test_pages_are_scoped_monotone_and_rollback_with_business_transaction(self):
        first = self.freeze()
        self.freeze(seq=2, paid=2000, office=OTHER)
        last = self.freeze(seq=3, paid=3000)
        with self.assertRaisesRegex(RuntimeError, "시험"):
            with tx(self.dong):
                self.freeze(seq=4)
                raise RuntimeError("시험")
        page = self.mod.local_page(self.dong, DONG, 0, 1)
        self.assertEqual([first], [doc for _, doc in page])
        later = self.mod.local_page(self.dong, DONG, page[-1][0], 10)
        self.assertEqual([last], [doc for _, doc in later])
        self.assertGreater(later[0][0], page[0][0])
        self.assertEqual(3, self.mod.next_floor(self.dong, DAY, DONG))
        self.assertEqual({(DAY, 1), (DAY, 3)}, self.mod.signed_rounds_for_dates(self.dong, DONG, [DAY, DAY]))
        self.assertEqual(set(), self.mod.signed_rounds_for_dates(self.dong, DONG, []))
        self.assertEqual(set(), self.mod.signed_rounds_for_dates(self.hq, DONG, [DAY]))
        for cursor, limit in ((-1, 1), (False, 1), (0, 0), (0, 10**6)):
            with self.assertRaises(ValueError):
                self.mod.local_page(self.dong, DONG, cursor, limit)


if __name__ == "__main__":
    unittest.main(verbosity=2)
