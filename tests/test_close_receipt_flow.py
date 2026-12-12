"""가상 동·본청 장부로 회차 기록과 실제 백업 복구 뒤의 수신 확인을 검증한다."""
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

import test_peer_sync as fixture
from dgpc import close, core, peer_close, peer_sync, store


DONG = "가상A동"
DAY = core.today_kst()


class CloseReceiptFlow(unittest.TestCase):
    def setUp(self):
        fixture.PeerSyncTest.setUp(self)
        self.hq, self.dong = self.a[0], self.b[0]

    def status(self, con, day=DAY):
        return close.day_summary(con, day)["peer"]["receipt_status"]

    def test_offline_round_retry_correction_and_field_privacy(self):
        result = close.close_day(self.dong, DAY, client_req_id="offline-first")
        self.assertEqual(result["seq"], 1)
        state = self.status(self.dong)
        entry, = state["entries"]
        self.assertEqual((entry["state"], entry["pending_rounds"]), ("PENDING", [1]))
        self.assertEqual(close.close_day(self.dong, DAY, client_req_id="offline-first")["seq"], 1)
        self.assertEqual(close.close_day(self.dong, DAY, client_req_id="office-edit")["seq"], 2)
        self.assertEqual(self.status(self.dong)["entries"][0]["pending_rounds"], [1, 2])
        self.assertIsNone(close.day_summary(self.dong, DAY, crew_id="")["peer"])
        self.assertNotIn("receipt_status", close.close_info(self.dong, DAY).get("summary", {}))
        peer_sync.configure(self.dong, {"enabled": False})
        self.assertIsNone(close.day_summary(self.dong, DAY)["peer"])

    def test_released_witness_and_disabled_sync_still_show_owned_receipts(self):
        fixture.PeerSyncTest.pair(self)
        self.a[1].listen()
        close.close_day(self.dong, DAY)
        self.b[1].sync_one(self.a[2]["node_id"])
        peer_sync.remove(self.dong, self.a[2]["node_id"])
        saved, = self.status(self.dong)["entries"]
        self.assertEqual((saved["confirmed_rounds"], saved["pending_rounds"], saved["state"]), ([1], [], "CONFIRMED"))
        self.assertNotIn(self.a[2]["node_id"], json.dumps(saved))
        peer_sync.configure(self.dong, {"enabled": False})
        overview = close.day_summary(self.dong, DAY)
        self.assertIsNone(overview["peer"])
        self.assertEqual(overview["closed"]["seq"], 1)
        self.assertEqual(overview["receipt_archive"]["receipt_status"]["entries"][0]["confirmed_rounds"], [1])
        self.assertNotIn("receipt_archive", close.day_summary(self.dong, DAY, crew_id=""))

    def test_a_changed_local_frozen_summary_is_visible_even_offline(self):
        close.close_day(self.dong, DAY)
        self.dong.execute("UPDATE peer_close_frozen SET figures_json=? WHERE work_date=? AND seq=1",
                          (json.dumps({DONG: {**peer_close._blank(), "total": 5}}), DAY))
        entry, = self.status(self.dong)["entries"]
        self.assertEqual((entry["state"], entry["conflict_rounds"]), ("CONFLICT", [1]))

    def test_a_business_round_from_another_district_cannot_complete_a_local_statement(self):
        close.close_day(self.dong, DAY)
        self.dong.execute("UPDATE day_close_log SET office_scope=? WHERE work_date=? AND seq=1", ("가상B동", DAY))
        entry, = self.status(self.dong)["entries"]
        self.assertEqual((entry["state"], entry["local_round"], entry["missing_rounds"]), ("MISSING", 0, [1]))

    def test_new_district_does_not_inherit_previous_manifest_when_only_it_starts_sync(self):
        for own, remote in ((self.a, self.b), (self.b, self.a)):
            peer_sync.approve(own[0], {"card": remote[2], "scope": "*"})
            own[1].listen()
        close.close_day(self.dong, DAY)
        self.a[1].sync_one(self.b[2]["node_id"])
        self.assertEqual(self.status(self.hq)["entries"][0]["local_round"], 1)
        peer_sync.configure(self.dong, {"enabled": True, "scope": "가상B동", "label": "새 담당 동",
                                        "host": "127.0.0.1", "port": self.b[2]["port"]})
        self.b[1].sync_one(self.a[2]["node_id"])
        entry, = self.status(self.hq)["entries"]
        self.assertEqual((entry["dong"], entry["local_round"], entry["confirmed_rounds"]), ("가상B동", 0, []))

    def test_legacy_district_round_is_identified_after_upgrade_and_old_backup_keeps_ledger_identity(self):
        from dgpc import close_receipt_store
        with tempfile.TemporaryDirectory(prefix="donggu-round-upgrade-") as folder:
            previous = [m for m in store.MIGRATIONS if m[0] <= 21]
            env = {"DG_STATE": str(Path(folder) / "old office"), "DG_DB_KEY": "synthetic-old-key",
                   "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring"}
            with patch.dict(os.environ, env), patch.object(store, "LATEST", 21), patch.object(store, "MIGRATIONS", previous):
                old = store.connect(create=True)
                try:
                    peer_sync.configure(old, {"enabled": True, "label": "구버전 시험 동", "scope": "충장동",
                                              "host": "127.0.0.1", "port": fixture.free_port()})
                    # 0.14.70의 마감 행과 당시 동 집계를 보관한다. 확인증 서명 표는 아직 없다.
                    old.execute("""INSERT INTO day_close_log(id,work_date,seq,closed_at,summary_json)
                        VALUES('legacy-close',?,1,?,'{}')""", (DAY, core.now()))
                    peer_close.freeze(old, DAY, 1, refs={"reviewed": {}})
                    archive = store.backup_to(old, Path(folder) / "old.dgbak", "synthetic-legacy-archive")
                    self.assertEqual(old.execute("PRAGMA user_version").fetchone()[0], 21)
                finally:
                    old.close()
            with patch.dict(os.environ, env):
                upgraded = store.connect()
            try:
                self.assertEqual(upgraded.execute("PRAGMA user_version").fetchone()[0], store.LATEST)
                public = close_receipt_store.identity(upgraded)
                peer_sync.configure(upgraded, {"enabled": True, "label": "시험 동", "scope": "충장동",
                                               "host": "127.0.0.1", "port": fixture.free_port()})
                self.assertEqual(self.status(upgraded)["entries"][0]["state"], "LEGACY")
                self.assertEqual(close.close_day(upgraded, DAY)["seq"], 2)
                self.assertEqual(self.status(upgraded)["entries"][0]["pending_rounds"], [2])
                peer_sync.configure(upgraded, {"enabled": True, "label": "새 담당 동", "scope": "동명동",
                                               "host": "127.0.0.1", "port": fixture.free_port()})
                self.assertFalse(close.day_summary(upgraded, DAY)["closes"])
                self.assertIsNone(core.close_info(upgraded, DAY))
            finally:
                upgraded.close()
            with patch.dict(os.environ, {**env, "DG_STATE": str(Path(folder) / "restored office")}):
                store.restore_from(archive, "synthetic-legacy-archive")
                restored = store.connect()
            try:
                self.assertEqual(close_receipt_store.identity(restored), public)
            finally:
                restored.close()

    def test_signed_receipts_survive_district_rollback_and_repair_keeps_old_round(self):
        fixture.PeerSyncTest.pair(self)
        hq_runtime, dong_runtime = self.a[1], self.b[1]
        hq_runtime.listen()
        dong_runtime.listen()
        original_card = self.b[2]

        def exchange(district_runtime, district_node):
            for _ in range(3):
                district_runtime.sync_one(self.a[2]["node_id"])
                hq_runtime.sync_one(district_node)

        close.close_day(self.dong, DAY, client_req_id="first-round")
        exchange(dong_runtime, original_card["node_id"])
        self.assertEqual(self.status(self.dong)["entries"][0]["confirmed_rounds"], [1])
        self.assertEqual(self.status(self.hq)["entries"][0]["confirmed_round"], 1)
        with tempfile.TemporaryDirectory(prefix="donggu-round-archive-") as folder:
            archive = store.backup_to(self.dong, Path(folder) / "district.dgbak", "synthetic-round-archive")
            close.close_day(self.dong, DAY, client_req_id="second-round")
            exchange(dong_runtime, original_card["node_id"])
            self.assertEqual(self.status(self.hq)["entries"][0]["confirmed_rounds"], [1, 2])
            dong_runtime.close()
            restored_state = str(Path(folder) / "district restored")
            with patch.dict(os.environ, {"DG_STATE": restored_state, "DG_DB_KEY": "synthetic-restore-key",
                                         "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring"}):
                store.restore_from(archive, "synthetic-round-archive")
                restored = store.connect()
            try:
                self.assertFalse(peer_sync.status(restored)["enabled"])
                config = peer_sync.configure(restored, {"enabled": True, "label": "복구 가상동", "scope": DONG,
                                                        "host": "127.0.0.1", "port": fixture.free_port()})
                card = config["card"]
                self.assertNotEqual(card["node_id"], original_card["node_id"])
                peer_sync.remove(self.hq, original_card["node_id"])
                peer_sync.approve(restored, {"card": self.a[2], "scope": DONG})
                peer_sync.approve(self.hq, {"card": card, "scope": DONG})
                runtime = peer_sync.Runtime(restored, threading.RLock(), interval=90)
                try:
                    runtime.listen()
                    exchange(runtime, card["node_id"])
                    entry = self.status(restored)["entries"][0]
                    self.assertEqual((entry["state"], entry["local_round"], entry["confirmed_round"],
                                      entry["missing_rounds"]), ("MISSING", 1, 2, [2]))
                    with core.tx(restored):
                        # 통신 설정과 무관하게 숫자가 보존되는지 검사한 후 같은 시험 장부를 원상 복귀.
                        restored.execute("SAVEPOINT solo_fixture")
                        peer_sync.configure(restored, {"enabled": False})
                        self.assertEqual(close.close_day(restored, DAY)["seq"], 3)
                        restored.execute("ROLLBACK TO solo_fixture")
                        restored.execute("RELEASE solo_fixture")
                    self.assertEqual(close.close_day(restored, DAY, client_req_id="repair-round")["seq"], 3)
                    exchange(runtime, card["node_id"])
                    repaired = self.status(restored)["entries"][0]
                    self.assertEqual((repaired["confirmed_round"], repaired["missing_rounds"]), (3, [2]))
                    office = self.status(self.hq)["entries"][0]
                    self.assertEqual((office["confirmed_rounds"], office["missing_rounds"]), ([1, 2, 3], [2]))
                    self.assertFalse(restored.execute("SELECT 1 FROM day_close_log WHERE work_date=? AND seq=2", (DAY,)).fetchone())
                finally:
                    runtime.close()
            finally:
                restored.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
