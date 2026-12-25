"""서로 연결되지 않은 가상 PC의 발행번호, 종전 휴대폰 번호, 백업 복원을 확인한다."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pc"))
from dgpc import assign, core, devices, finance, intake, peer_numbers, privacy, reports, results, store

NODE_A = "37" * 32
NODE_B = NODE_A[:-1] + "6"  # 짧은 앞자리만 쓰면 같은 번호가 되는 두 PC
PASSWORD = "test-only-number-backup"


class PeerNumberTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="dg-peer-numbers-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.day = core.today_kst()
        self.year = self.day[:4]
        self.payload = {"name": "가상 신청인", "phone": "01000000000", "address": "가상로 1",
                        "dong": "", "planned_date": self.day, "items": [{"name": "가상 품목", "qty": 1}]}

    def state(self, name):
        return patch.dict(os.environ, DG_STATE=str(self.root / name), DG_DB_KEY="synthetic-number-db-key")

    @contextmanager
    def database(self, name):
        with self.state(name), closing(store.connect(create=True)) as con:
            yield con

    def enroll(self, con, node):
        from dgpc import peer_numbers
        return peer_numbers.enable(con, node)

    def test_independent_offices_get_different_numbers_while_legacy_stays_searchable(self):
        issued = []
        for office, node in (("a", NODE_A), ("b", NODE_B)):
            with self.database(office) as con:
                legacy = intake.create_request(con, self.payload)
                self.assertEqual(legacy["receipt_no"], f"DG-{self.day.replace('-', '')}-0001")
                self.assertEqual(legacy["levy_no"], f"{self.year}-00-00001")
                self.enroll(con, node)
                first = intake.create_request(con, self.payload)
                self.assertNotEqual(legacy["receipt_no"], first["receipt_no"])
                self.assertNotEqual(legacy["levy_no"], first["levy_no"])
                self.enroll(con, node)
                second = intake.create_request(con, self.payload)
                for row in (legacy, first, second):
                    for number in (row["receipt_no"], row["levy_no"]):
                        self.assertEqual([x["id"] for x in intake.list_requests(con, number)], [row["id"]])
                self.assertTrue(first["receipt_no"].endswith("-0001"))
                self.assertTrue(second["receipt_no"].endswith("-0002"))
                self.assertTrue(second["levy_no"].endswith("-00002"))
                issued.append((first["receipt_no"], first["levy_no"]))
        self.assertNotEqual(issued[0][0], issued[1][0])
        self.assertNotEqual(issued[0][1], issued[1][1])

    def test_csv_and_field_intake_issue_the_same_pc_series(self):
        with self.database("csv") as con:
            self.enroll(con, NODE_A)
            raw = "이름,연락처,배출 주소,품목1\n가상 CSV,01000000001,가상로 2,가상 품목\n".encode()
            imported = intake.import_requests(con, raw, preview=False)["receipts"][0]
            rid = str(uuid.uuid4())
            with core.tx(con):
                field = results._field_request(con, rid, self.payload, "synthetic-field")
            self.assertTrue(imported.endswith("-0001"))
            self.assertEqual(field, imported[:-1] + "2")
            levy, = con.execute("SELECT levy_no FROM request WHERE id=?", (rid,)).fetchone()
            self.assertIn("-P", levy)
            self.assertTrue(levy.endswith("-00002"))

    def test_print_stats_and_finance_preserve_full_pc_numbers(self):
        from dgpc import server
        with self.database("print") as con:
            self.enroll(con, NODE_A)
            row = intake.create_request(con, self.payload)
            receipt, levy = row["receipt_no"], row["levy_no"]
            self.assertRegex(receipt, r"^DG-[0-9]{8}-P[A-Z2-7]{13}-[A-Z2-7]{13}-0001$")
            self.assertRegex(levy, r"^[0-9]{4}-00-P[A-Z2-7]{13}-[A-Z2-7]{13}-00001$")
            handler = object.__new__(server.Handler)
            with patch.object(server, "CON", con):
                printed = handler.receipt_html(row["id"])
                label = handler.labels_html([row["id"]])
            from pc_tool import qr_png_data_uri
            for value in (receipt, levy):
                self.assertIn(value, printed)
                self.assertIn(value, reports.stats_csv(con, self.day, self.day).decode("utf-8-sig"))
            self.assertIn(qr_png_data_uri(receipt)[0], label)
            self.assertIn(receipt, label)
            raw = f"부과번호,PC 접수번호,금액,납부일\n{levy},{receipt},1000,{self.day}\n".encode()
            preview = finance.import_recon(con, raw)
            self.assertEqual(preview["rows"][0]["request_id"], row["id"])
            finance.import_recon(con, raw, False, preview_token=preview["preview_token"])
            self.assertEqual(con.execute("SELECT levy_no FROM recon_exception").fetchone()[0], levy)

    def test_old_phone_numbers_distinguish_different_ids_and_replay_idempotently(self):
        source_receipt = f"DG-{self.day.replace('-', '')}-0001"
        ids = [str(uuid.uuid4()), str(uuid.uuid4())]
        issued = []
        for office, node, rids in (("a", NODE_A, ids), ("b", NODE_B, ids[:1])):
            with self.database(office) as con:
                con.execute("INSERT INTO dong(id,name,sort,updated_at,code) VALUES(?,?,?,?,?)",
                            (str(uuid.uuid4()), "가상동", 100, core.now(), "A1" if office == "a" else "B2"))
                legacy = intake.create_request(con, self.payload)
                self.enroll(con, node)
                for rid in rids:
                    r = {**self.payload, "request_id": rid, "receipt_no": source_receipt, "dong": "가상동",
                         "received_at": self.day + "T00:00:00Z"}
                    source = {"state": {"mode": "SOLO", "requests": [r]}}
                    saved = results.import_solo(con, rid.encode(), "", opened=source)
                    self.assertEqual(saved["requests"], 1)
                    self.assertTrue(results.import_solo(con, rid.encode(), "", opened=source)["duplicate_file"])
                unique = [tuple(con.execute("SELECT receipt_no,levy_no FROM request WHERE id=?", (rid,)).fetchone()) for rid in rids]
                for rec, levy in unique:
                    self.assertTrue(rec.startswith(source_receipt + "-M"))
                    self.assertTrue(levy.startswith(f"{self.year}-00-M"))
                self.assertEqual(len({pair[0] for pair in unique}), len(rids))
                self.assertEqual(len({pair[1] for pair in unique}), len(rids))
                self.assertEqual({x["id"] for x in intake.list_requests(con, source_receipt)}, {legacy["id"], *rids})
                self.assertEqual(con.execute("SELECT receipt_no FROM request WHERE id=?", (legacy["id"],)).fetchone()[0], source_receipt)
                issued.append(unique[0])
        self.assertEqual(issued[0], issued[1])

    def test_original_phone_receipt_only_posts_money_when_unambiguous(self):
        original = "DG-20220101-0001"
        with self.database("bank") as con:
            self.enroll(con, NODE_A)
            first, second = str(uuid.uuid4()), str(uuid.uuid4())
            def mobile(rid):
                src = {"state": {"mode": "SOLO", "requests": [{**self.payload, "request_id": rid, "receipt_no": original}]}}
                results.import_solo(con, rid.encode(), "", opened=src)
                return con.execute("SELECT receipt_no,levy_no FROM request WHERE id=?", (rid,)).fetchone()
            def match(receipt, levy=""):
                raw = f"부과번호,PC 접수번호,금액,납부일\n{levy},{receipt},1000,{self.day}\n".encode()
                return finance.parse_recon(con, raw)["rows"][0]
            first_no, first_levy = mobile(first)
            self.assertTrue(first_levy.startswith("2022-00-M"))
            self.assertEqual(match(original)["request_id"], first)
            second_no, second_levy = mobile(second)
            self.assertEqual(match(original)["status"], "UNMATCHED")
            self.assertEqual(match(original, second_levy)["request_id"], second)
            self.assertEqual(match(second_no)["request_id"], second)
            self.assertEqual(match(first_no, second_levy)["status"], "UNMATCHED")
            self.assertEqual(match(first_no, first_levy)["request_id"], first)
            # 참여 전 인쇄된 PC 접수번호도 같은 번호라면 부과번호로만 결제 대상을 확정한다.
            legacy = intake.create_request(con, self.payload)
            con.execute("UPDATE request SET receipt_no=? WHERE id=?", (original, legacy["id"]))
            self.assertEqual(match(original)["status"], "UNMATCHED")
            self.assertEqual(match(original, legacy["levy_no"])["request_id"], legacy["id"])
            self.assertEqual(match(original, first_levy)["request_id"], first)

    def test_already_imported_solo_id_keeps_printed_number_and_resident_data(self):
        source_receipt = f"DG-{self.day.replace('-', '')}-0099"
        mobile = {**self.payload, "request_id": str(uuid.uuid4()), "receipt_no": source_receipt,
                  "received_at": self.day + "T00:00:00Z"}
        with self.database("original-solo") as con:
            results.import_solo(con, b"first", "", opened={"state": {"mode": "SOLO", "requests": [mobile]}})
            next_ = intake.create_request(con, self.payload)
            self.assertTrue(next_["receipt_no"].endswith("-0100"))
            self.enroll(con, NODE_A)
            changed = {**mobile, "name": "가상 정정", "receipt_no": next_["receipt_no"]}
            info = results.import_solo(con, b"second", "", opened={"state": {"mode": "SOLO", "requests": [changed]}})
            self.assertEqual((info["new"], info["already"]), (0, 1))
            row = con.execute("SELECT receipt_no,levy_no,name FROM request WHERE id=?", (mobile["request_id"],)).fetchone()
            self.assertEqual(tuple(row), (source_receipt, f"{self.year}-00-00001", self.payload["name"]))

    def test_overlapping_mobile_imports_issue_one_number_for_one_source_id(self):
        mobile = {**self.payload, "request_id": str(uuid.uuid4()), "receipt_no": "DG-20260101-0042"}
        source = {"state": {"mode": "SOLO", "requests": [mobile]}}
        gate = threading.Barrier(2)

        @contextmanager
        def simultaneous_apply(con):
            gate.wait(10)
            with core.tx(con):
                yield

        with self.database("concurrent") as first, closing(store.connect()) as second:
            self.enroll(first, NODE_A)
            with patch.object(results, "tx", simultaneous_apply), ThreadPoolExecutor(2) as pool:
                attempts = [pool.submit(results.import_solo, con, raw, "", opened=source)
                            for con, raw in ((first, b"wire-one"), (second, b"wire-two"))]
                saved = [f.result() for f in attempts]
            self.assertEqual(sorted((s["requests"], s["already"]) for s in saved), [(0, 1), (1, 0)])
            self.assertEqual(first.execute("SELECT count(*) FROM request").fetchone()[0], 1)

    def test_duplicate_source_id_in_one_mobile_file_never_attaches_to_wrong_resident(self):
        mobile = {**self.payload, "request_id": str(uuid.uuid4()), "receipt_no": "DG-20260101-0042"}
        source = {"state": {"mode": "SOLO", "requests": [mobile, {**mobile, "name": "가상 다른 신청"}]}}
        with self.database("disputed") as con:
            self.enroll(con, NODE_A)
            for preview in (True, False):
                with self.assertRaisesRegex(core.UserError, "접수 ID"):
                    results.import_solo(con, b"duplicate source id", "", preview=preview, opened=source)
            self.assertEqual(con.execute("SELECT count(*) FROM request").fetchone()[0], 0)

    def test_disabled_sync_and_scope_changes_keep_existing_issuer(self):
        from dgpc import peer_numbers, peer_sync
        with self.database("disabled") as con:
            cfg = {"enabled": True, "label": "가상 사무소", "scope": "*", "host": "127.0.0.1", "port": 8876}
            card = peer_sync.configure(con, cfg)["card"]
            first = intake.create_request(con, self.payload)
            peer_sync.configure(con, {"enabled": False})
        with self.database("disabled") as con:
            second = intake.create_request(con, self.payload)
            current_dong = con.execute("SELECT name FROM dong WHERE active=1 LIMIT 1").fetchone()[0]
            changed = peer_sync.configure(con, {**cfg, "label": "가상 새 이름", "scope": current_dong})["card"]
            third = intake.create_request(con, self.payload)
            self.assertEqual(card["issuer"], peer_numbers.issuer_for_node(card["node_id"]))
            self.assertEqual((changed["node_id"], changed["issuer"]), (card["node_id"], card["issuer"]))
            for column, width in (("receipt_no", 4), ("levy_no", 5)):
                self.assertEqual(first[column][:-width], third[column][:-width])
                self.assertEqual([int(x[column][-width:]) for x in (first, second, third)], [1, 2, 3])

    def test_restore_revokes_peer_certificates_cursors_and_receiver_data_atomically(self):
        from dgpc import peer_sync
        setup = {"enabled": True, "label": "가상 사무소", "scope": "*", "host": "127.0.0.1", "port": 8876}
        with self.database("other") as con:
            other = peer_sync.configure(con, {**setup, "port": 8877})["card"]
        archive = self.root / "paired.bak"
        with self.database("paired") as con:
            original = peer_sync.configure(con, setup)["card"]
            peer_sync.approve(con, {"card": other, "scope": "*"})
            self.assertTrue(peer_sync.status(con)["peers"])
            con.execute("INSERT INTO peer_record_cursor(peer_id,scope,seq) VALUES(?,?,?)", (other["node_id"], "*", 4))
            con.execute("INSERT INTO peer_record_cursor(peer_id,scope,seq) VALUES(?,?,?)", ("c4" * 32, "*", 2))
            con.execute("INSERT INTO peer_record_received(peer_id,rid,seq,dong,received_at,record_json,lineage) VALUES(?,?,?,?,?,?,?)",
                        (other["node_id"], str(uuid.uuid4()), 4, "", core.now(), "{}", "ae" * 32))
            store.backup_to(con, archive, PASSWORD)
        with self.state("paired"):
            with patch.object(peer_sync, "reset_after_restore", side_effect=ValueError("가상 복원 중단")):
                with self.assertRaisesRegex(ValueError, "가상 복원 중단"):
                    store.restore_from(archive, PASSWORD)
        with self.database("paired") as con:
            self.assertEqual(peer_sync.status(con)["card"], original)
            self.assertEqual(con.execute("SELECT count(*) FROM peer_record_received").fetchone()[0], 1)
        with self.state("paired"):
            store.restore_from(archive, PASSWORD)
        with self.database("paired") as con:
            self.assertFalse(peer_sync.status(con)["enabled"])
            for table in ("peer_local", "peer_partner", "peer_record_cursor", "peer_record_received"):
                self.assertEqual(con.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
            new = peer_sync.configure(con, setup)["card"]
            for field in ("node_id", "issuer", "cert_pem"):
                self.assertNotEqual(new[field], original[field])

    def test_restoring_stale_peer_backup_twice_preserves_paper_and_retires_issuer(self):
        archive = self.root / "peer.bak"
        with self.database("source") as con:
            self.enroll(con, NODE_A)
            old = intake.create_request(con, self.payload)
            store.backup_to(con, archive, PASSWORD)
            outstanding = intake.create_request(con, self.payload)
        allocated = [outstanding]
        for target in ("source", "replacement"):
            with self.state(target):
                store.restore_from(archive, PASSWORD)
            with self.database(target) as con:
                self.assertEqual(tuple(con.execute("SELECT receipt_no,levy_no FROM request WHERE id=?", (old["id"],)).fetchone()),
                                 (old["receipt_no"], old["levy_no"]))
                offline = intake.create_request(con, self.payload)
                self.enroll(con, NODE_A)
                online = intake.create_request(con, self.payload)
                self.assertEqual(offline["receipt_no"][:-4], online["receipt_no"][:-4])
                allocated.extend([offline, online])
        for field in ("receipt_no", "levy_no"):
            self.assertEqual(len(set(x[field] for x in allocated)), len(allocated))

    # ---- 단독 PC 복원: 백업 뒤에 나간 접수·부과번호와 목록 갱신본 번호를 다시 쓰지 않는다
    def office(self, con):
        for name, code in (("가상동", "A1"), ("가상새동", "B2")):
            con.execute("INSERT INTO dong(id,name,sort,updated_at,code) VALUES(?,?,?,?,?)", (str(uuid.uuid4()), name, 100, core.now(), code))
        return devices.save_crew(con, {"name": "가상 수거팀"})

    def receive(self, con, dong="가상동"):
        return intake.create_request(con, {**self.payload, "dong": dong})

    def confirm(self, con, crew, date, *requests):
        batch, = assign.confirm_plan(con, date, {crew: [{"request_id": r["id"]} for r in requests]})
        return batch["assign_ver"]

    def later(self, days):
        return (dt.date.fromisoformat(self.day) + dt.timedelta(days=days)).isoformat()

    def assert_unique(self, issued):
        for field in ("receipt_no", "levy_no"):
            self.assertEqual(len({r[field] for r in issued}), len(issued), sorted(r[field] for r in issued))

    def test_solo_restore_skips_past_numbers_and_list_versions_issued_after_the_backup(self):
        archive, tomorrow = self.root / "solo-skip.bak", self.later(1)
        with self.database("shop") as con:
            crew = self.office(con)
            old = self.receive(con)
            self.assertEqual(self.confirm(con, crew, self.day, old), 1)
            store.backup_to(con, archive, PASSWORD)
            lost = [self.receive(con), self.receive(con), self.receive(con, "가상새동")]
            self.assertEqual([r["receipt_no"][-4:] for r in lost], ["0002", "0003", "0004"], "복원하지 않은 PC는 하나씩 늘어난다")
            self.assertEqual([self.confirm(con, crew, self.day, old, lost[0]) for _ in range(3)], [2, 3, 4])
            self.assertEqual([self.confirm(con, crew, tomorrow, lost[1]) for _ in range(2)], [1, 2])
        # 같은 자리(지금 DB를 읽을 수 있음)와 새 PC(지금 DB 없음)
        for target in ("shop", "new-pc"):
            with self.subTest(target=target):
                with self.state(target):
                    skipped = store.restore_from(archive, PASSWORD)["number_skip"]
                self.assertTrue(all(skipped[k] >= 1000 for k in ("receipt", "levy", "list")), skipped)
                with self.database(target) as con:
                    self.assertEqual(core.one(con, "SELECT receipt_no,levy_no FROM request"), {k: old[k] for k in ("receipt_no", "levy_no")})
                    new = [self.receive(con), self.receive(con), self.receive(con, "가상새동"), self.receive(con, "가상새동")]
                    self.assert_unique([old, *lost, *new])
                    serial = lambda r, field: int(r[field].rsplit("-", 1)[1])
                    self.assertGreater(serial(new[0], "receipt_no"), 1000)
                    self.assertEqual([serial(r, "receipt_no") - serial(new[0], "receipt_no") for r in new], [0, 1, 2, 3], "한 번만 건너뛴다")
                    self.assertEqual(serial(new[1], "levy_no") - serial(new[0], "levy_no"), 1)
                    self.assertGreater(serial(new[2], "levy_no"), 1000, "백업에 없던 동 코드도 건너뛴다")
                    self.assertEqual(serial(new[3], "levy_no") - serial(new[2], "levy_no"), 1)
                    self.assertTrue(peer_numbers.valid_levy_no(new[0]["levy_no"]))
                    self.assertEqual({r["id"] for r in intake.list_requests(con, new[0]["receipt_no"])}, {new[0]["id"]})
                    versions = [self.confirm(con, crew, self.day, old) for _ in range(2)]
                    self.assertGreater(versions[0], 1000)
                    self.assertEqual(versions[1], versions[0] + 1)
                    self.assertGreater(self.confirm(con, crew, tomorrow, new[0]), 1000, "백업 뒤에 처음 만든 날짜의 목록도 더 큰 번호")
                    self.assertEqual(self.confirm(con, crew, self.later(40), new[1]), 1, "먼 뒷날의 목록은 1부터")
                    self.assertEqual(peer_numbers.next_receipt_no(con, tomorrow.replace("-", "")), f"DG-{tomorrow.replace('-', '')}-0001", "복원한 다음 날은 1번부터")
                    self.assertTrue(peer_numbers.next_levy_no(con, str(int(self.year) + 1), "A1").endswith("-00001"))

    def test_repeated_solo_restores_never_reissue_numbers(self):
        first, second = self.root / "first.bak", self.root / "second.bak"
        clock = dt.datetime.now(dt.timezone.utc)
        with self.database("origin") as con:
            crew = self.office(con)
            old = self.receive(con)
            store.backup_to(con, first, PASSWORD)
            issued, versions = [old, self.receive(con)], [self.confirm(con, crew, self.day, old)]

        def restore(target, archive, minutes):
            with self.state(target), patch.object(peer_numbers, "_utc_now", return_value=clock + dt.timedelta(minutes=minutes)):
                store.restore_from(archive, PASSWORD)

        def work(target, count=3):
            with self.database(target) as con:
                issued.extend(self.receive(con) for _ in range(count))
                versions.append(self.confirm(con, crew, self.day, old))
                if target == "pc2" and not second.exists():
                    store.backup_to(con, second, PASSWORD)
                    issued.append(self.receive(con))
                    versions.append(self.confirm(con, crew, self.day, old))
        # 같은 백업을 새 PC 두 대에 차례로(앞 복원본의 번호를 알 길이 없음), 복원본의 백업을 다시, 같은 자리에 같은 백업·더 옛 백업을 연달아
        for target, archive, minutes in (("pc2", first, 1), ("pc3", first, 31), ("pc4", second, 61), ("pc4", second, 61), ("pc4", first, 61)):
            restore(target, archive, minutes)
            work(target)
        self.assert_unique(issued)
        self.assertEqual(len(set(versions)), len(versions), versions)

    def test_restore_over_a_readable_database_skips_past_every_number_it_issued(self):
        """백업 뒤 한꺼번에 많이 접수해 기본으로 건너뛰는 수를 넘었어도, 지금 DB에 남은 번호는 정확히 피한다."""
        archive = self.root / "bulk.bak"
        with self.database("bulk") as con:
            crew = self.office(con)
            old = self.receive(con)
            store.backup_to(con, archive, PASSWORD)
            bulk = self.receive(con)
            con.execute("UPDATE request SET receipt_no=?,levy_no=? WHERE id=?",
                        (bulk["receipt_no"][:-4] + "7000", bulk["levy_no"][:-5] + "07000", bulk["id"]))
            self.confirm(con, crew, self.day, old)
            con.execute("UPDATE assignment_batch SET assign_ver=7000")
        for _ in range(2):  # 번호를 내기 전에 같은 백업을 한 번 더 복원해도 잊지 않는다
            with self.state("bulk"):
                store.restore_from(archive, PASSWORD)
        with self.database("bulk") as con:
            new = self.receive(con)
            self.assertGreater(int(new["receipt_no"].rsplit("-", 1)[1]), 7000)
            self.assertGreater(int(new["levy_no"].rsplit("-", 1)[1]), 7000)
            self.assertGreater(self.confirm(con, crew, self.day, old), 7000)

    def test_failed_intake_after_restore_does_not_lose_the_skip(self):
        archive = self.root / "rollback.bak"
        with self.database("rollback") as con:
            self.office(con)
            self.receive(con)
            store.backup_to(con, archive, PASSWORD)
        with self.state("rollback"):
            store.restore_from(archive, PASSWORD)
        with self.database("rollback") as con:
            with patch.object(intake, "_insert_item", side_effect=ValueError("가상 저장 실패")), self.assertRaisesRegex(ValueError, "가상 저장 실패"):
                self.receive(con)
            self.assertGreater(int(self.receive(con)["receipt_no"].rsplit("-", 1)[1]), 1000)

    def test_restoring_a_backup_without_number_tables_still_opens_and_skips(self):
        """이력·설정 표와 부과번호가 없던 아주 오래된 백업: 원래 접수에는 구조를 올릴 때 늘 붙는 번호, 새 접수부터 건너뛴 번호."""
        archive, day = self.root / "ancient.bak", self.day.replace("-", "")
        with patch.object(store, "MIGRATIONS", store.MIGRATIONS[:1]), self.database("ancient") as con:
            con.executemany("INSERT INTO request(id,receipt_no,name,phone,address,status,received_at,updated_at) VALUES(?,?,?,?,?,'RECEIVED',?,?)",
                            [(str(uuid.uuid4()), f"DG-{day}-000{n}", "가상 신청인", "01000000000", "가상로 1", core.now(), core.now()) for n in (1, 2)])
            store.backup_to(con, archive, PASSWORD)
        old, _ = store.open_backup(archive, PASSWORD)
        with closing(old):
            old.execute("DROP INDEX ux_request_levy")
            old.execute("ALTER TABLE request DROP COLUMN levy_no")
            for table in ("meta", "audit_log", "assignment_batch"):
                old.execute(f"DROP TABLE {table}")
            old.execute("PRAGMA user_version=0")
        with self.state("ancient-new"):
            store.restore_from(archive, PASSWORD)
        with self.database("ancient-new") as con:
            self.assertEqual([tuple(r) for r in con.execute("SELECT receipt_no,levy_no FROM request ORDER BY receipt_no")],
                             [(f"DG-{day}-000{n}", f"{self.year}-00-0000{n}") for n in (1, 2)])
            new = self.receive(con, "")
            self.assertGreater(int(new["receipt_no"].rsplit("-", 1)[1]), 1000)
            self.assertGreater(int(new["levy_no"].rsplit("-", 1)[1]), 1000)

    def test_restored_peer_keeps_short_serials_but_skips_list_versions(self):
        archive = self.root / "peer-list.bak"
        with self.database("peer-list") as con:
            crew = self.office(con)
            self.enroll(con, NODE_A)
            old = self.receive(con)
            store.backup_to(con, archive, PASSWORD)
            self.assertEqual(self.confirm(con, crew, self.day, old), 1)
        with self.state("peer-list"):
            self.assertEqual(set(store.restore_from(archive, PASSWORD)["number_skip"]), {"list"})
        with self.database("peer-list") as con:
            new = self.receive(con)
            self.assertTrue(new["receipt_no"].endswith("-0001"), "새 발행처 표시로 이미 구분된다")
            self.assertTrue(new["levy_no"].endswith("-00001"))
            self.assertGreater(self.confirm(con, crew, self.day, old), 1000)

    def test_restoring_solo_backup_to_peer_keeps_peer_numbering(self):
        archive = self.root / "solo.bak"
        previous = [step for step in store.MIGRATIONS if step[0] <= 18]
        with patch.object(store, "MIGRATIONS", previous), self.database("solo") as con:
            self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], 18)
            row = intake.create_request(con, self.payload)
            store.backup_to(con, archive, PASSWORD)
        with self.database("peer") as con:
            self.enroll(con, NODE_B)
        for target, peer in (("peer", True), ("new-solo", False)):
            with self.state(target):
                store.restore_from(archive, PASSWORD)
            with self.database(target) as con:
                new = intake.create_request(con, self.payload)
                self.assertEqual("-P" in new["receipt_no"], peer)
                self.assertEqual("-P" in new["levy_no"], peer)
                self.assertEqual(con.execute("SELECT receipt_no FROM request WHERE id=?", (row["id"],)).fetchone()[0], row["receipt_no"])

    def test_stale_restore_keeps_original_purge_time_and_scrubs_history_and_summaries(self):
        archive = self.root / "pre-purge.bak"
        previous = [step for step in store.MIGRATIONS if step[0] <= 18]
        with patch.object(store, "MIGRATIONS", previous), self.database("privacy") as con:
            row = intake.create_request(con, self.payload)
            keep = intake.create_request(con, {**self.payload, "name": "가상 보존 신청인"})
            rid, receipt = row["id"], row["receipt_no"]
            summary = [{"receipt_no": receipt, "name": self.payload["name"], "phone": self.payload["phone"]}]
            con.execute("INSERT INTO day_close_log(id,work_date,seq,closed_at,summary_json) VALUES(?,?,1,?,?)",
                        ("test-close", self.day, core.now(), json.dumps(summary, ensure_ascii=False)))
            con.execute("INSERT INTO request_version VALUES(?,?,?,?,?)", (rid, 1, json.dumps(self.payload, ensure_ascii=False), "가상 사유", core.now()))
            intake.add_contact(con, rid, {"kind": "문의", "content": "가상 재연락 번호"})
            store.backup_to(con, archive, PASSWORD)
        with self.database("privacy") as con:
            deleted = core.now()
            with core.tx(con):
                privacy.pseudonymize(con, rid, deleted)
        with self.state("privacy"):
            store.restore_from(archive, PASSWORD)
        with self.database("privacy") as con:
            restored = core.one(con, "SELECT * FROM request WHERE id=?", (rid,))
            self.assertEqual((restored["name"], restored["phone"], restored["address"], restored["pii_purged_at"]),
                             (privacy.PURGED, privacy.PURGED_PHONE, privacy.PURGED, deleted))
            self.assertEqual(restored["receipt_no"], receipt)
            self.assertEqual(restored["chosung"], core.chosung_key(privacy.PURGED, privacy.PURGED))
            self.assertEqual(con.execute("SELECT content FROM contact_log WHERE request_id=?", (rid,)).fetchone()[0], privacy.PURGED)
            self.assertNotIn("phone", json.loads(con.execute("SELECT snapshot_json FROM request_version WHERE request_id=?", (rid,)).fetchone()[0]))
            scrubbed = json.loads(con.execute("SELECT summary_json FROM day_close_log WHERE id='test-close'").fetchone()[0])
            self.assertEqual(scrubbed, [{"receipt_no": receipt, "name": privacy.PURGED, "phone": privacy.PURGED_PHONE}])
            self.assertEqual(con.execute("SELECT name FROM request WHERE id=?", (keep["id"],)).fetchone()[0], "가상 보존 신청인")
            self.assertTrue(privacy.verify_audit(con)["ok"])
            self.assertIsNotNone(con.execute("SELECT id FROM audit_log WHERE entity='privacy' AND action='PURGE_PII'").fetchone())

    def test_purge_marker_survives_intermediate_backup_before_record_existed(self):
        empty, stale = self.root / "empty.bak", self.root / "stale.bak"
        with self.database("history") as con:
            store.backup_to(con, empty, PASSWORD)
            row = intake.create_request(con, self.payload)
            store.backup_to(con, stale, PASSWORD)
            timestamp = core.now()
            with core.tx(con):
                privacy.pseudonymize(con, row["id"], timestamp)
                con.execute("INSERT INTO peer_record_suppressed(lineage) VALUES(?)", ("af" * 32,))
                con.execute("INSERT INTO peer_record_seen(witness) VALUES(?)", ("bd" * 32,))
        for backup in (empty, stale):
            with self.state("history"):
                store.restore_from(backup, PASSWORD)
        with self.database("history") as con:
            value = con.execute("SELECT phone,pii_purged_at FROM request WHERE id=?", (row["id"],)).fetchone()
            self.assertEqual(tuple(value), (privacy.PURGED_PHONE, timestamp))
            self.assertIsNotNone(con.execute("SELECT 1 FROM peer_record_suppressed WHERE lineage=?", ("af" * 32,)).fetchone())
            self.assertIsNotNone(con.execute("SELECT 1 FROM peer_record_seen WHERE witness=?", ("bd" * 32,)).fetchone())

    def test_mobile_replays_cannot_recreate_missing_purged_requests_or_photos(self):
        from dgpc import devices, field_intake_file, photos
        with self.database("missing-purged-ids") as con:
            solo, field, linked, photo = (str(uuid.uuid4()) for _ in range(4))
            con.executemany("INSERT INTO restore_pii_tombstone VALUES(?,?)", [(i, core.now()) for i in (solo, field, linked, photo)])
            with self.subTest(source="단독 백업"):
                src = {"state": {"mode": "SOLO", "requests": [{**self.payload, "request_id": solo, "receipt_no": "DG-20260101-0042"}]}}
                for preview in (True, False):
                    result = results.import_solo(con, b"old solo", "", opened=src, preview=preview)
                    self.assertEqual((result["new"], result["invalid"]), (0, 1))
                self.assertIsNone(con.execute("SELECT id FROM request WHERE id=?", (solo,)).fetchone())
            with self.subTest(source="현장 접수 파일"):
                devices.ensure_pc_keys(con)
                entry = {**self.payload, "id": field, "kind": "intake", "received_at": core.now()}
                with self.assertRaisesRegex(core.UserError, "파기"):
                    field_intake_file.review(con, {"work_date": self.day, "entries": [entry]}, "synthetic")
                with self.assertRaisesRegex(core.UserError, "파기"), core.tx(con):
                    results._field_request(con, field, self.payload, "synthetic-field")
            dev = "synthetic-device"
            con.execute("INSERT INTO device(id,kex_pub,sign_pub,status,registered_at,confirmed_at) VALUES(?,?,?,'ACTIVE',?,?)",
                        (dev, b"test", b"test", core.now(), core.now()))
            with self.subTest(source="등록 휴대폰 결과"):
                event = {"seq": 1, "event_id": str(uuid.uuid4()), "request_id": linked, "kind": "FIELD_INTAKE", "body": self.payload}
                prep = {"sha": "ab" * 32, "dev_id": dev, "payload": {"events": [event]}, "release": "TEST0001"}
                saved = results.import_result(con, b"old result", prepared=prep)
                self.assertEqual(saved.get("purged"), 1)
                body = con.execute("SELECT body_json FROM result_event WHERE event_id=?", (event["event_id"],)).fetchone()[0]
                self.assertEqual(json.loads(body), {"pii_purged": True})
                self.assertIsNone(con.execute("SELECT id FROM request WHERE id=?", (linked,)).fetchone())
            with self.subTest(source="사진"):
                raw = b"synthetic old private photo"
                item = {"request_id": photo, "photo_id": str(uuid.uuid4()), "raw": raw, "sha256": hashlib.sha256(raw).hexdigest(),
                        "phase": "AFTER", "ok": True}
                prep = {"sha": "bc" * 32, "dev_id": dev, "photos": [item], "release": "TEST0002"}
                self.assertEqual(photos.import_photos(con, b"old photo", prepared=prep).get("purged"), 1)
                self.assertIsNone(photos.photo_bytes(con, item["photo_id"]))


if __name__ == "__main__":
    unittest.main()
