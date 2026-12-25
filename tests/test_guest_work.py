"""미등록폰 결과 파일을 실제 PC API에서 검토하고 한 번만 반영한다."""

import base64
import datetime as dt
import json
from io import BytesIO
import os
import unittest
import uuid
from unittest.mock import patch

import test_guest_list as lists
import test_label_usage_api as fixtures
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from dgpc import area, close, core, guest_work, ops, server, service
from PIL import Image


def encode(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


class GuestWorkTests(fixtures.UsageHTTPCase):
    assign = lists.GuestListTests.assign
    open = lists.GuestListTests.open

    def setUp(self):
        super().setUp()
        self.day = core.today_kst()
        self.team = service.save_crew(self.con, {"name": "가상 현장팀"})
        self.req, self.line = self.request()
        self.batch = self.assign(self.req)

    def post_ok(self, path, body, cookie=None):
        status, data, _ = self.post(path, body, cookie or self.worker_cookie)
        self.assertEqual(status, 200, data)
        return data

    def work_list(self):
        opened = self.open(self.post_ok("guest-work-lists", {"batch_id": self.batch}))
        self.assertEqual(opened["schema"], "dg.guest-work/1")
        self.assertNotIn(self.req["id"], json.dumps(opened))
        return opened

    def file(self, pack, entries):
        key = base64.urlsafe_b64decode(pack["return_key"] + "=")
        iv = os.urandom(12)
        data = AESGCM(key).encrypt(iv, json.dumps({"entries": entries}).encode(), pack["ticket"].encode())
        return {
            "file": {
                "schema": "dg.guest-return/1",
                "ticket": pack["ticket"],
                "iv": encode(iv),
                "ciphertext": encode(data),
            }
        }

    def entry(self, kind, **fields):
        return {"id": str(uuid.uuid4()), "kind": kind, **fields}

    def test_explicit_previous_day_result_and_today_reassignment(self):
        today = dt.date.fromisoformat(self.day)
        yesterday = (today - dt.timedelta(days=1)).isoformat()
        picked_up, _ = self.request()
        missed, _ = self.request()
        older, _ = self.request()
        old_batch = self.assign(older, work_date=(today - dt.timedelta(days=2)).isoformat())
        previous = self.assign(picked_up, missed, work_date=yesterday)
        def issue(batch, **extra):
            return self.post("guest-work-lists", {"batch_id": batch, **extra}, self.worker_cookie)[0:2]

        self.assertEqual(issue(previous)[0], 400)
        self.assertEqual(issue(old_batch, previous_day=True)[0], 400)
        self.assertEqual(issue(self.batch, previous_day=True)[0], 400)
        status, data = issue(previous, previous_day=True)
        self.assertEqual(status, 200, data)
        pack = self.open(data)
        self.assertEqual((pack["work_date"], pack["entry_until"]), (yesterday, self.day))
        self.assertEqual(data["entry_until"], self.day)
        self.assertEqual([s["seq"] for s in pack["stops"]], [1, 2])

        unload = self.entry("unload", site="합성 하차지", weight_kg=1)
        self.assertEqual(self.post("guest-work-preview", self.file(pack, [unload]), self.worker_cookie)[0], 400)
        self.receive_collection_stock()
        entry = self.entry("collection", seq=1, qty=[1], confirmed=[3], labels_checked=True,
                           additions=[], reason="전일 실제 수거")
        body = self.file(pack, [entry])
        reviewed = self.post_ok("guest-work-preview", body)
        self.assertEqual(reviewed["work_date"], yesterday)
        self.assertEqual(self.post_ok("guest-work-apply", {**body, "preview_token": reviewed["preview_token"]}),
                         {"applied": 1, "duplicates": 0})
        self.assertTrue(core.one(self.con, "SELECT device_ts FROM result_event WHERE request_id=?", (picked_up["id"],))["device_ts"].startswith(yesterday))

        move = {"action": "reschedule", "ids": [missed["id"]], "date": self.day, "code": "REVISIT", "from_date": yesterday}
        self.assertEqual(self.post_ok("requests/bulk", move)["changed"], 1)
        self.assertEqual(self.post("requests/bulk", move, self.worker_cookie)[0], 409)
        status, data = issue(self.assign(missed), include_route=True)
        self.assertEqual(status, 200, data)
        today_pack = self.open(data)
        self.assertNotIn("entry_until", today_pack)
        today_result = self.entry("collection", seq=1, qty=[1], confirmed=[3], labels_checked=True,
                                  additions=[], reason="오늘 재방문")
        today_body = self.file(today_pack, [today_result])
        today_review = self.post_ok("guest-work-preview", today_body)
        self.assertEqual(today_review["work_date"], self.day)
        self.assertEqual(self.post_ok("guest-work-apply", {**today_body, "preview_token": today_review["preview_token"]}),
                         {"applied": 1, "duplicates": 0})
        event = core.one(self.con, "SELECT device_ts FROM result_event WHERE request_id=?", (missed["id"],))
        self.assertEqual(dt.datetime.fromisoformat(event["device_ts"]).astimezone(core.KST).date(), today)
        close.close_day(self.con, yesterday)
        self.assertEqual(issue(previous, previous_day=True)[0], 400)

    def test_review_apply_idempotence_and_fields(self):
        self.receive_collection_stock()
        pack = self.work_list()
        entries = [
            self.entry(
                "collection",
                seq=1,
                qty=[1],
                confirmed=[2],
                labels_checked=True,
                additions=[{"name": "가상 의자", "qty": 1, "collected": 1}],
                reason="현장 수량 확인",
            ),
            self.entry(
                "intake",
                name="가상 접수인",
                phone="01012345678",
                address="가상로 17",
                dong="",
                items=[{"name": "가상 물건", "qty": 2}],
            ),
            self.entry("unload", site="가상 반입지", weight_kg=21.5),
        ]
        body = self.file(pack, entries)
        reviewed = self.post_ok("guest-work-preview", body)
        self.assertEqual(len(reviewed["rows"]), 3)
        self.assertTrue(all(not r["duplicate"] for r in reviewed["rows"]))
        self.assertIn("가상 의자", reviewed["rows"][0]["detail"])
        self.assertIn("가상로 17", reviewed["rows"][1]["detail"])

        def counts():
            return [
                self.con.execute("SELECT COUNT(*) FROM " + table).fetchone()[0]
                for table in ("request", "unload_log", "result_event", "device")
            ]

        self.assertEqual(counts(), [1, 0, 0, 0])
        self.assertEqual(self.post("guest-work-apply", body, self.worker_cookie)[0], 400)
        data = {**body, "preview_token": reviewed["preview_token"]}
        self.assertNotEqual(self.post("guest-work-apply", data, self.admin_cookie)[0], 200)
        self.assertEqual(self.post_ok("guest-work-apply", data), {"applied": 3, "duplicates": 0})
        expected = counts()
        self.assertEqual(expected[:2], [2, 1])
        self.assertGreater(expected[2], 0)
        self.assertEqual(expected[3], 0)
        self.assertEqual(service.get_request(self.con, self.req["id"])["status"], "PARTIAL")
        intake = core.one(self.con, "SELECT id,origin_device FROM request WHERE address=?", ("가상로 17",))
        self.assertTrue(intake["origin_device"])
        self.assertIsNone(service.get_request(self.con, intake["id"])["items"][0]["unit_price"])
        self.assertEqual(self.post_ok("guest-work-apply", data), {"applied": 0, "duplicates": 3})
        new = self.file(self.work_list(), entries)
        again = self.post_ok("guest-work-preview", new, self.admin_cookie)
        self.assertTrue(all(r["duplicate"] for r in again["rows"]))
        self.assertEqual(
            self.post_ok("guest-work-apply", {**new, "preview_token": again["preview_token"]}, self.admin_cookie),
            {"applied": 0, "duplicates": 3},
        )
        self.assertEqual(counts(), expected)
        for scope in (None, self.team):
            history = [row for row in ops.recent_imports(self.con, crew_id=scope) if row["counts"].get("guest_entry")]
            self.assertEqual({r["counts"]["guest_entry"] for r in history}, {e["id"] for e in entries})
            self.assertEqual(len(history), 3)
            self.assertTrue(all(r["crew"] == "가상 현장팀" for r in history))
        self.assertFalse(ops.recent_imports(self.con, crew_id="다른 팀"))
        entries[2]["weight_kg"] = 999
        self.assertNotEqual(self.post("guest-work-preview", self.file(pack, entries), self.worker_cookie)[0], 200)

    def test_changed_assignment_stale_collection_bad_file_and_closed_day(self):
        pack = self.work_list()
        unload = self.entry("unload", site="가상 반입지", weight_kg=2)
        collection = self.entry("collection", seq=1, qty=[3], reason="", additions=[])
        body = self.file(pack, [unload, collection])
        review = self.post_ok("guest-work-preview", body)
        for bad in ({"iv": "----"}, {"ticket": "bad"}, {"ciphertext": "AA"}):
            self.assertEqual(
                self.post("guest-work-preview", {"file": {**body["file"], **bad}}, self.worker_cookie)[0], 400
            )
        for entry in ({**collection, "qty": [4]}, {**collection, "seq": 99}, {**unload, "weight_kg": -1}):
            self.assertNotEqual(self.post("guest-work-preview", self.file(pack, [entry]), self.worker_cookie)[0], 200)
        with core.tx(self.con):
            self.con.execute("UPDATE request SET req_ver=req_ver+1 WHERE id=?", (self.req["id"],))
        self.assertNotEqual(
            self.post("guest-work-apply", {**body, "preview_token": review["preview_token"]}, self.worker_cookie)[0],
            200,
        )
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM unload_log").fetchone()[0], 0)
        body = self.file(pack, [unload])
        self.assign(self.req)
        self.assertNotEqual(self.post("guest-work-preview", body, self.worker_cookie)[0], 200)
        self.batch = self.assign(self.req)
        body = self.file(self.work_list(), [unload])
        review = self.post_ok("guest-work-preview", body)
        close.close_day(self.con, self.day, "합성 자료 마감")
        self.assertNotEqual(
            self.post("guest-work-apply", {**body, "preview_token": review["preview_token"]}, self.worker_cookie)[0],
            200,
        )
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM unload_log").fetchone()[0], 0)

    def test_legacy_collection_needs_confirmation_and_stock_then_retries_once(self):
        pack = self.work_list()
        item = self.entry("collection", seq=1, qty=[3], reason="", additions=[])
        unload = self.entry("unload", site="가상 반입지", weight_kg=22)
        file = self.file(pack, [item, unload])
        preview = self.post_ok("guest-work-preview", file)
        held = preview["rows"][0]
        self.assertIn("실물", held["held"])
        self.assertEqual(held["confirm_labels"], item["id"])
        result = self.post_ok("guest-work-apply", {**file, "preview_token": preview["preview_token"]})
        self.assertEqual((result["applied"], result["held"], result["duplicates"]), (1, 1, 0))
        checked = {**file, "confirmed_labels": [item["id"]]}
        preview = self.post_ok("guest-work-preview", checked)
        self.assertIn("3장 부족", preview["rows"][0]["held"])
        self.assertTrue(preview["rows"][1]["duplicate"])
        self.assertNotEqual(service.get_request(self.con, self.req["id"])["status"], "DONE")
        self.receive_collection_stock()
        self.assertNotEqual(self.post("guest-work-apply", {**checked, "preview_token": preview["preview_token"]}, self.worker_cookie)[0], 200)
        preview = self.post_ok("guest-work-preview", checked)
        self.assertFalse(preview["rows"][0].get("held"))
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM numbered_label_allocation").fetchone()[0], 0)
        result = self.post_ok("guest-work-apply", {**checked, "preview_token": preview["preview_token"]})
        self.assertEqual((result["applied"], result["duplicates"]), (1, 1))
        self.assertEqual(service.get_request(self.con, self.req["id"])["status"], "DONE")
        duplicate = self.post_ok("guest-work-preview", file)
        self.assertTrue(all(row["duplicate"] for row in duplicate["rows"]))
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM numbered_label_allocation").fetchone()[0], 3)

    def test_zero_collection_needs_no_labels(self):
        pack = self.work_list()
        item = self.entry("collection", seq=1, qty=[0], additions=[], reason="현장에 없음")
        file = self.file(pack, [item])
        for bad in ("yes", 1, None):
            invalid = self.file(pack, [{**item, "labels_checked": bad}])
            self.assertEqual(self.post("guest-work-preview", invalid, self.worker_cookie)[0], 400)
        unrelated = {**file, "confirmed_labels": [str(uuid.uuid4())]}
        self.assertEqual(self.post("guest-work-preview", unrelated, self.worker_cookie)[0], 400)
        preview = self.post_ok("guest-work-preview", file)
        self.assertFalse(preview["rows"][0].get("held"))
        result = self.post_ok("guest-work-apply", {**file, "preview_token": preview["preview_token"]})
        self.assertEqual(result["applied"], 1)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM numbered_label_allocation").fetchone()[0], 0)

    def test_collection_photo_integrity_and_replay(self):
        pack = self.work_list()
        jpeg = BytesIO()
        Image.new("RGB", (16, 12), "green").save(jpeg, "JPEG")
        photo = {"phase": "BEFORE", "jpeg": base64.b64encode(jpeg.getvalue()).decode()}
        entry = self.entry("collection", seq=1, qty=[3], additions=[], reason="", photos=[photo])
        for photos in ([{**photo, "phase": "UNKNOWN"}], [photo, photo], [{**photo, "jpeg": "YWJj"}]):
            bad = self.file(pack, [{**entry, "photos": photos}])
            self.assertEqual(self.post("guest-work-preview", bad, self.worker_cookie)[0], 400)
        body = self.file(pack, [entry])
        held = self.post_ok("guest-work-preview", body)
        self.assertTrue(held["rows"][0]["held"])
        self.post_ok("guest-work-apply", {**body, "preview_token": held["preview_token"]})
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM photo").fetchone()[0], 0)
        self.receive_collection_stock()
        body["confirmed_labels"] = [entry["id"]]
        preview = self.post_ok("guest-work-preview", body)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM photo").fetchone()[0], 0)
        apply = {**body, "preview_token": preview["preview_token"]}
        self.assertEqual(self.post_ok("guest-work-apply", apply)["applied"], 1)
        again = self.post_ok("guest-work-preview", body)
        self.assertEqual(self.post_ok("guest-work-apply", {**body, "preview_token": again["preview_token"]})["duplicates"], 1)
        rows = self.con.execute("SELECT request_id, phase, data FROM photo").fetchall()
        self.assertEqual([tuple(row) for row in rows], [(self.req["id"], "BEFORE", jpeg.getvalue())])

    def test_two_visits_cannot_spend_the_same_labels(self):
        second, _ = self.request()
        self.batch = self.assign(self.req, second)
        visit = lambda seq: self.entry("collection", seq=seq, qty=[3], additions=[], reason="", labels_checked=True)
        body = {**self.file(self.work_list(), [visit(1), visit(2)]), "request_ack": True}
        dong = area.get_dong(self.con, "충장동")["id"]
        service.receive_range(self.con, "1001", "1004", dong_id=dong, received_on=self.day)
        service.receive_range(self.con, "2001", "2003", dong_id=area.get_dong(self.con, "동명동")["id"], received_on=self.day)
        preview = self.post_ok("guest-work-preview", body)
        self.assertFalse(preview["rows"][0].get("held"))
        self.assertIn("2장 부족", preview["rows"][1]["held"])
        result = self.post_ok("guest-work-apply", {**body, "preview_token": preview["preview_token"]})
        self.assertEqual(result, {"applied": 1, "duplicates": 0, "held": 1})
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM numbered_label_allocation").fetchone()[0], 3)
        service.receive_range(self.con, "1005", "1006", dong_id=dong, received_on=self.day)
        preview = self.post_ok("guest-work-preview", body)
        self.assertTrue(preview["rows"][0]["duplicate"])
        self.assertNotIn("ack", preview)
        result = self.post_ok("guest-work-apply", {**body, "preview_token": preview["preview_token"]})
        self.assertTrue(result["ack"].startswith("DGACK1:"))
        self.assertEqual((result["applied"], result["duplicates"]), (1, 1))
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM numbered_label_allocation").fetchone()[0], 6)

    def test_work_permissions(self):
        for path in ("guest-work-lists", "guest-work-preview", "guest-work-apply"):
            for role in ("ADMIN", "INTAKE", "FIELD", "DONG", "LEAD"):
                self.assertEqual(server.allowed(role, "POST", path), role in ("ADMIN", "INTAKE"))

    def test_visit_markers_are_scoped_to_the_original_visit_and_old_tickets_still_open(self):
        first, second = self.work_list(), self.work_list()

        def decode(pack):
            text = pack["ticket"]
            return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))

        old_header = guest_work._ticket_header(self.con)
        start = len(old_header)
        self.assertEqual(decode(first)[start:start + 8], b"DGVISIT1")
        self.assertNotEqual(first["return_key"], second["return_key"])
        self.assertNotEqual(first["ticket"], second["ticket"])
        self.assertEqual(decode(first)[start:start+32], decode(second)[start:start+32])
        self.assertNotIn(self.req["id"].encode(), decode(first))
        with core.tx(self.con):
            self.con.execute("UPDATE request SET address=? WHERE id=?", ("가상 변경주소", self.req["id"]))
        moved = self.work_list()
        self.assertNotEqual(first["stops"][0]["address"], moved["stops"][0]["address"])
        self.assertNotEqual(decode(first)[start:start+32], decode(moved)[start:start+32])
        with core.tx(self.con):
            self.con.execute("UPDATE request SET req_ver=req_ver+1 WHERE id=?", (self.req["id"],))
        new = self.work_list()
        self.assertNotEqual(decode(moved)[start:start+32], decode(new)[start:start+32])
        with patch.object(guest_work, "_visit_header", return_value=b""):
            legacy = self.work_list()
        entry = self.entry("unload", site="가상 반입지", weight_kg=15)
        for pack in [first, new, legacy]:
            rows = self.post_ok("guest-work-preview", self.file(pack, [entry]))["rows"]
            self.assertEqual(len(rows), 1)

    def test_legacy_intake_dong_never_blocks_the_rest_of_a_guest_work_file(self):
        intake = self.entry("intake", name="가상 신청인", phone="01012345678", address="가상로 55",
                            dong="가상법정동", items=[{"name": "가상 의자", "qty": 1}])
        body = self.file(self.work_list(), [intake, self.entry("unload", site="가상 반입지", weight_kg=15)])
        review = self.post_ok("guest-work-preview", body)
        self.assertIn("행정동 확인", review["rows"][0]["detail"])
        self.assertIn("가상법정동", review["rows"][0]["detail"])
        saved = self.post_ok("guest-work-apply", {**body, "preview_token": review["preview_token"]})
        self.assertEqual(saved["applied"], 2)
        self.assertFalse(core.one(self.con, "SELECT dong FROM request WHERE address='가상로 55'")["dong"])

    def test_administrative_dong_review_matches_final_intake(self):
        pack = self.work_list()
        intake = self.entry(
            "intake",
            name="가상 신청인",
            phone="01012345678",
            address="가상로 55",
            dong="충장동",
            items=[{"name": "가상 소파", "qty": 1}],
        )
        body = self.file(pack, [intake])
        with patch("dgpc.area.detect_dong", return_value={"source": "ADDR", "dong": "동명동"}):
            review = self.post_ok("guest-work-preview", body)
            self.assertIn("동명동", review["rows"][0]["detail"])
        with patch("dgpc.area.detect_dong", return_value={"source": "ADDR", "dong": "충장동"}):
            status, _, _ = self.post(
                "guest-work-apply", {**body, "preview_token": review["preview_token"]}, self.worker_cookie
            )
            self.assertEqual(status, 409)
            self.assertEqual(self.con.execute("SELECT COUNT(*) FROM request").fetchone()[0], 1)
            review = self.post_ok("guest-work-preview", body)
            self.post_ok("guest-work-apply", {**body, "preview_token": review["preview_token"]})
        self.assertEqual(core.one(self.con, "SELECT dong FROM request WHERE address='가상로 55'")["dong"], "충장동")

    def test_file_binding_expiry_partial_replay_and_atomic_domain_failure(self):
        pack = self.work_list()
        unload = self.entry("unload", site="첫 반입지", weight_kg=15)
        body = self.file(pack, [unload])
        preview = self.post_ok("guest-work-preview", body)
        with patch("dgpc.guest_work.REVIEW_SECONDS", -1):
            status, _, _ = self.post(
                "guest-work-apply", {**body, "preview_token": preview["preview_token"]}, self.worker_cookie
            )
            self.assertNotEqual(status, 200)
        altered = self.file(pack, [{**unload, "weight_kg": 16}])
        self.assertNotEqual(
            self.post("guest-work-apply", {**altered, "preview_token": preview["preview_token"]}, self.worker_cookie)[
                0
            ],
            200,
        )
        self.post_ok("guest-work-apply", {**body, "preview_token": preview["preview_token"]})
        second = self.entry("unload", site="다른 반입지", weight_kg=20)
        intake = self.entry(
            "intake",
            name="가상 신청인",
            phone="01012345678",
            address="가상로 56",
            dong="",
            items=[{"name": "가상 소파", "qty": 1}],
        )
        mixed = self.file(pack, [unload, intake, second])
        preview = self.post_ok("guest-work-preview", mixed)
        self.assertEqual([r["duplicate"] for r in preview["rows"]], [True, False, False])
        with patch("dgpc.assign.add_unload", side_effect=core.UserError("합성 하차 저장 실패")):
            self.assertNotEqual(
                self.post(
                    "guest-work-apply", {**mixed, "preview_token": preview["preview_token"]}, self.worker_cookie
                )[0],
                200,
            )
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM request").fetchone()[0], 1)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM audit_log WHERE entity='guest_work'").fetchone()[0], 1)
        self.assertEqual(
            self.post_ok("guest-work-apply", {**mixed, "preview_token": preview["preview_token"]}),
            {"applied": 2, "duplicates": 1},
        )
        close.close_day(self.con, self.day, "합성 자료 마감")
        self.assertEqual(
            self.post_ok("guest-work-apply", {**mixed, "preview_token": preview["preview_token"]}),
            {"applied": 0, "duplicates": 3},
        )

    def test_team_close_distinguishes_issue_from_receipt_and_recovers_guest_results(self):
        self.receive_collection_stock()
        row = lambda: close.day_summary(self.con, self.day, self.team)["result_recovery"][0]
        self.assertEqual(row()["receipt_status"], "UNSENT")
        self.post_ok("guest-lists", {"batch_id": self.batch})
        self.assertEqual(row()["receipt_status"], "UNSENT")
        pack = self.work_list()
        self.assertEqual(row()["receipt_status"], "GUEST_ISSUED")
        self.assertEqual(row()["stage"], "WAITING")
        self.assertIsNone(row()["receipt_confirmed_at"])
        self.assertEqual(close.crews_without_result(self.con, self.day)[0]["crew_id"], self.team)

        def pending_count():
            return next(i["count"] for i in ops.pending(self.con, self.day)["items"] if i["key"] == "no_result_crews")

        self.assertEqual(pending_count(), 1)
        self.assertEqual(close.day_summary(self.con, self.day, "other-team")["result_recovery"], [])
        body = self.file(pack, [self.entry("collection", seq=1, qty=[3], reason="", additions=[], labels_checked=True)])
        review = self.post_ok("guest-work-preview", body)
        self.assertEqual(row()["missing"], 1)
        self.post_ok("guest-work-apply", {**body, "preview_token": review["preview_token"]})
        result = row()
        self.assertEqual(
            (result["receipt_status"], result["stage"], result["applied"], result["pc"], result["missing"]),
            ("GUEST_ISSUED", "COMPLETE", 1, 0, 0),
        )
        self.assertEqual(close.crews_without_result(self.con, self.day), [])
        self.assertEqual(pending_count(), 0)

    def test_empty_bundle_and_location_bodies_get_a_plain_answer(self):
        for path, words in (("bundles", "배차"), (f"requests/{self.req['id']}/location", "위치")):
            for body in ({}, []):
                status, reply, _ = self.post(path, body, self.worker_cookie)
                self.assertEqual((path, status), (path, 400))
                self.assertIn(words, reply["error"])

    def test_restored_pc_explains_the_missing_issue_record(self):
        body = self.file(self.work_list(), [self.entry("unload", site="가상 반입지", weight_kg=2)])
        with core.tx(self.con):
            self.con.execute("DELETE FROM audit_log WHERE entity='guest_work_list'")
        status, reply, _ = self.post("guest-work-preview", body, self.worker_cookie)
        self.assertEqual(status, 400)
        for words in ("발급 기록이 없습니다", "백업에서 복원", "[수거 처리]", "접수"):
            self.assertIn(words, reply["error"])


if __name__ == "__main__":
    unittest.main()
