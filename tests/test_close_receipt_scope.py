"""합성 SQLCipher 장부에서 마감의 담당 동과 이관 수납 숫자의 서명 경계를 검증한다."""
import copy
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import test_peer_close as close_fixture
import test_peer_sync as sync_fixture
from dgpc import area, close, close_receipt_store as proof, core, peer_close, peer_sync, service, store


A, B, DAY, OLD = close_fixture.A, close_fixture.B, close_fixture.DAY, close_fixture.OLD


class CloseReceiptScope(unittest.TestCase):
    request = close_fixture.PeerCloseTests.request
    transfer = close_fixture.PeerCloseTests.transfer

    def setUp(self):
        sync_fixture.PeerSyncTest.setUp(self)
        sync_fixture.PeerSyncTest.pair(self)
        self.hq, self.dong = self.a[0], self.b[0]

    def change_district(self, district):
        peer_sync.configure(self.dong, {"enabled": True, "scope": district, "label": district,
                            "host": "127.0.0.1", "port": self.b[2]["port"]})

    @staticmethod
    def receive(db, peer, manifest):
        peer_close.ingest(db, peer, manifest, scope=manifest["scope"], complete=True)
        db.execute("UPDATE peer_partner SET state='OK',last_ok=? WHERE node_id=?", (core.now(), peer))

    def test_role_change_keeps_today_and_requested_history_in_their_own_district(self):
        self.request(self.dong)
        close.close_day(self.dong, DAY)
        figures, refs = (json.loads(v) for v in self.dong.execute("""SELECT figures_json,refs_json
            FROM peer_close_frozen WHERE work_date=? AND seq=1""", (DAY,)).fetchone())
        self.assertEqual((figures[A]["carried"], refs["reviewed_total"]["open"]), (1, 1))
        close.close_day(self.dong, OLD)
        self.change_district(B)
        peer_sync.approve(self.hq, {"card": self.b[2], "scope": B})
        switched = peer_close.outbound(self.dong, "*", want=[OLD])
        by_date = {d["work_date"]: d for d in switched["days"]}
        self.assertEqual(by_date.get(DAY, {"seq": 0})["seq"], 0)
        self.assertEqual((by_date[OLD]["state"], by_date[OLD]["seq"]), ("NONE", 0))
        self.receive(self.hq, self.b[2]["node_id"], switched)
        district = close.day_summary(self.dong, DAY)["peer"]["receipt_status"]
        self.assertEqual(district["local_round"], 0)
        hq = close.day_summary(self.hq, DAY)["peer"]
        self.assertEqual(hq["sources"][0]["status"], "NONE")
        entry, = hq["receipt_status"]["entries"]
        self.assertEqual((entry["state"], entry["local_round"]), ("NO_ROUND", 0))

        self.assertEqual(close.close_day(self.dong, DAY)["seq"], 2)
        self.change_district(A)
        restored = {d["work_date"]: d for d in peer_close.outbound(self.dong, "*")["days"]}
        self.assertEqual(restored[DAY]["seq"], 1)
        self.assertEqual(close.day_summary(self.dong, DAY)["peer"]["own"]["carried"], 1)

    def test_new_solo_round_is_private_and_migrated_unknown_scope_remains_legacy(self):
        peer_sync.configure(self.dong, {"enabled": False})
        close.close_day(self.dong, DAY)
        close.close_day(self.dong, OLD)
        self.dong.execute("UPDATE day_close_log SET office_scope=NULL WHERE work_date=?", (OLD,))
        self.change_district(B)
        saved = {d["work_date"]: d for d in peer_close.outbound(self.dong, B, want=[OLD])["days"]}
        self.assertNotIn(DAY, saved)
        legacy = saved[OLD]
        self.assertEqual((legacy["state"], legacy["seq"], legacy["frozen"]), ("CLOSED", 1, False))
        self.assertNotIn("reviewed_figures", legacy)

    def responsible_office(self):
        folder = self.enterContext(tempfile.TemporaryDirectory(prefix="dg-transfer-proof-"))
        with patch.dict(os.environ, DG_STATE=str(Path(folder) / "third"), DG_DB_KEY="synthetic-verified-transfer",
                        PYTHON_KEYRING_BACKEND="keyring.backends.null.Keyring"):
            db = store.connect(create=True)
        self.addCleanup(db.close)
        for name in (A, B):
            area.save_dong(db, {"name": name})
        card = peer_sync.configure(db, {"enabled": True, "scope": B, "label": B,
                                        "host": "127.0.0.1", "port": sync_fixture.free_port()})["card"]
        peer_sync.approve(db, {"card": self.b[2], "scope": A})
        peer_sync.approve(self.hq, {"card": card, "scope": B})
        peer_sync.approve(db, {"card": self.a[2], "scope": B})
        runtime = peer_sync.Runtime(db, threading.RLock(), interval=90)
        self.addCleanup(runtime.close)
        self.a[1].listen()
        return db, card, runtime

    def test_transferred_levy_and_later_payment_are_signed_once_and_keep_each_frozen_round(self):
        rid = self.transfer()
        db, card, runtime = self.responsible_office()
        origin = self.dong.execute("SELECT lineage FROM peer_close_local").fetchone()[0]
        statements, snapshots = [], []
        for seq, paid in ((1, 0), (2, 7000)):
            if paid:
                service.add_payment(self.dong, rid, {"amount": paid, "method": "현장 현금", "paid_on": DAY})
            self.receive(db, self.b[2]["node_id"], peer_close.outbound(self.dong, B))
            self.receive(self.hq, self.b[2]["node_id"], peer_close.outbound(self.dong, "*"))
            displayed = close.day_summary(db, DAY)["peer"]["by_dong"][B]
            self.assertEqual((displayed["total"], displayed["levied"], displayed["paid"]), (1, 15000, paid))
            close.close_day(db, DAY)
            frozen, refs = (json.loads(v) for v in db.execute("""SELECT figures_json,refs_json FROM peer_close_frozen
                WHERE work_date=? AND seq=?""", (DAY, seq)).fetchone())
            self.assertEqual(frozen, {})  # 원본 PC가 이미 본청에 제공하는 기여분을 B에서 또 세지 않는다.
            self.assertIn("reviewed_figures", refs)
            values = refs["reviewed_figures"][origin]
            self.assertEqual(values, {k: displayed[k] for k in (*peer_close.COUNTS, "pay")})
            self.assertEqual(refs["reviewed_total"], values)
            statement = proof.statements_for_day(db, proof.identity(db), B, DAY)[-1]
            self.assertEqual(statement["digest"], peer_close.receipt_digest(B, frozen, refs))
            self.assertNotEqual(statement["digest"], proof.summary_digest(B, frozen, refs["reviewed"]))
            manifest = peer_close.outbound(db, "*")
            self.receive(self.hq, card["node_id"], manifest)
            runtime.sync_one(self.a[2]["node_id"])
            received, details = (json.loads(v) for v in self.hq.execute("""SELECT figures_json,live_json FROM peer_close_day
                WHERE work_date=? AND peer_id=?""", (DAY, card["node_id"])).fetchone())
            self.assertEqual(details["reviewed_figures"], refs["reviewed_figures"])
            self.assertNotIn(rid, json.dumps(details))
            self.assertEqual(statement["digest"], peer_close.receipt_digest(B, received, details))
            hq = close.day_summary(self.hq, DAY)["peer"]
            combined = hq["combined"]
            self.assertEqual((combined["total"], combined["levied"], combined["paid"]), (1, 15000, paid))
            entry = next(e for e in hq["receipt_status"]["entries"] if e["dong"] == B)
            self.assertEqual((entry["state"], entry["confirmed_round"]), ("CONFIRMED", seq))
            changed = copy.deepcopy(details)
            changed["reviewed_figures"][origin]["paid"] += 1
            self.assertNotEqual(statement["digest"], peer_close.receipt_digest(B, received, changed))
            changed = copy.deepcopy(details)
            changed["reviewed_total"]["levied"] += 1
            self.assertNotEqual(statement["digest"], peer_close.receipt_digest(B, received, changed))
            restore = "UPDATE peer_close_day SET live_json=? WHERE work_date=? AND peer_id=?"
            self.hq.execute(restore, (json.dumps(changed), DAY, card["node_id"]))
            status = close.day_summary(self.hq, DAY)["peer"]["receipt_status"]
            mismatch = next(e for e in status["entries"] if e["dong"] == B)
            self.assertEqual((mismatch["state"], mismatch["conflict_rounds"]), ("CONFLICT", [seq]))
            self.hq.execute(restore, (json.dumps(details), DAY, card["node_id"]))
            statements.append(statement["digest"])
            snapshots.append(refs)
        self.assertNotEqual(statements[0], statements[1])
        first, = db.execute("SELECT refs_json FROM peer_close_frozen WHERE work_date=? AND seq=1", (DAY,)).fetchone()
        self.assertEqual(json.loads(first), snapshots[0])

    def test_corrupt_local_review_warns_without_transmitting_unknown_fields_or_blocking_normal_sync(self):
        close.close_day(self.dong, DAY)
        self.dong.execute("""UPDATE peer_close_frozen SET refs_json=json_set(refs_json,'$.reviewed_total.address','비공개')
            WHERE work_date=?""", (DAY,))
        state = close.day_summary(self.dong, DAY)["peer"]["receipt_status"]
        self.assertEqual(state["entries"][0]["state"], "INVALID")
        manifest = peer_close.outbound(self.dong, "*")
        self.assertNotIn("비공개", json.dumps(manifest, ensure_ascii=False))
        self.receive(self.hq, self.b[2]["node_id"], manifest)
        self.assertEqual(close.day_summary(self.hq, DAY)["peer"]["sources"][0]["status"], "CLOSED")

    def test_frozen_review_rejects_foreign_fields_and_unreviewed_keys_but_accepts_older_days(self):
        close.close_day(self.dong, DAY)
        original = peer_close.outbound(self.dong, A)
        day = original["days"][0]
        origin, mark = "1a2b3c4d", "a" * 64
        day["reviewed"] = {origin: mark}
        day.pop("reviewed_figures", None)
        day.pop("reviewed_total", None)
        parsed = peer_close._parse(original)["days"][DAY]
        self.assertNotIn("reviewed_figures", parsed)
        self.assertEqual(peer_close.receipt_digest(A, {}, parsed), proof.summary_digest(A, {}, {origin: mark}))
        clean = peer_close._blank()
        day["reviewed_figures"] = {origin: clean}
        day["reviewed_total"] = clean
        self.assertEqual(peer_close._parse(original)["days"][DAY]["reviewed_figures"], {origin: clean})
        for invalid in ({origin: {**clean, "address": "가상로"}}, {origin: {**clean, "pay": {"가상인": 1}}},
                        {origin: {**clean, "levied": -1}}, {origin: {**clean, "paid": True}}, {},
                        {"55667788": clean}, {origin: {**clean, "pay": {"UNPAID": False}}}):
            with self.subTest(invalid=invalid):
                invalid_manifest = copy.deepcopy(original)
                invalid_manifest["days"][0]["reviewed_figures"] = invalid
                with self.assertRaises(peer_close.PeerDataError):
                    peer_close._parse(invalid_manifest)
        for field, value in (("reviewed_total", {**clean, "phone": "000"}), ("frozen", False)):
            invalid_manifest = copy.deepcopy(original)
            invalid_manifest["days"][0][field] = value
            with self.assertRaises(peer_close.PeerDataError):
                peer_close._parse(invalid_manifest)


if __name__ == "__main__":
    unittest.main(verbosity=2)
