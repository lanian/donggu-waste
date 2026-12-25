"""가상 목록·서명 결과를 실제 PC 서버로 반입해 팀별 회수 근거를 검증."""
import socket
import uuid
import unittest
from unittest.mock import patch

from test_pc import Phone
from support.team_results import DAY, NEXT, TeamResults
from test_label_usage_api import UsageHTTPCase
from dgpc import close, core as C, finance, official_forms, peer_close, peer_sync, service as S
from dgpc.collection import read_traces
from dgpc.pc_collection import save as save_pc_collection
import dgproto as P


class TeamRecoveryTest(TeamResults, UsageHTTPCase):
    def summary(self, day=DAY, cookie=None):
        code, result = self.get(f"close?date={day}", cookie or self.admin_cookie)
        self.assertEqual(code, 200, result)
        return result

    def team_row(self, crew, day=DAY):
        return next(r for r in self.summary(day)["result_recovery"] if r["crew_id"] == crew)

    def test_send_screen_distinguishes_cancelled_visits_from_confirmed_empty_list(self):
        crew, phone = self.team("가상 전송팀")
        request, _ = self.request()
        batch = self.plan(DAY, crew, request)
        self.send(DAY, batch, phone)
        S.cancel_request(self.con, request["id"], code="RESIDENT")

        def batch_view(for_send):
            code, batches = self.get(f"batches?date={DAY}" + ("&for_send=1" if for_send else ""), self.admin_cookie)
            self.assertEqual(code, 200)
            return next(b for b in batches if b["id"] == batch["batch_id"])

        self.assertEqual(len(batch_view(False)["stops"]), 1)
        current = batch_view(True)
        self.assertEqual(current["stops"], [])
        self.assertTrue(current["bundles"][0]["sent_stops"])
        self.assertTrue(current["bundles"][0]["receipt_confirmed_at"])
        empty, stops, receipt = self.send(DAY, batch, phone, confirmed=False, at="00:25")
        self.assertEqual(stops, [])
        latest = batch_view(True)["bundles"][0]
        self.assertEqual(latest["id"], empty["bundle_id"])
        self.assertFalse(latest["sent_stops"])
        self.assertIsNone(latest["receipt_confirmed_at"])
        S.confirm_receipt(self.con, empty["bundle_id"], receipt)
        self.assertTrue(batch_view(True)["bundles"][0]["receipt_confirmed_at"])

    def test_no_result_receipt_if_an_event_cannot_be_saved_even_as_conflict(self):
        crew, phone = self.team("가상 저장 장애 팀")
        batch = self.plan(DAY, crew, self.request()[0], self.request()[0])
        _, stops, _ = self.send(DAY, batch, phone)
        events = [self.event(DAY, phone, stop) for stop in stops]
        failed_id = str(uuid.UUID(events[-1]["event_id"]))
        data = phone.seal({"schema": "dg.result/1", "work_date": DAY, "events": events}, P.TYPE_RESULT)
        self.con.execute(f"""CREATE TRIGGER fixture_block_event BEFORE INSERT ON result_event
            WHEN NEW.event_id='{failed_id}' BEGIN SELECT RAISE(ABORT, 'fixture storage failure'); END""")
        try:
            status, body, _ = self.post("import/result", data, self.admin_cookie)
            self.assertEqual(status, 400, body)
            self.assertIn("반영 확인 코드", body["error"])
            for table in ("result_import", "result_event", "result_seq"):
                self.assertEqual(self.con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0, table)
        finally:
            self.con.execute("DROP TRIGGER fixture_block_event")
        status, body, _ = self.post("import/result", data, self.admin_cookie)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["applied"], 2)
        self.assertTrue(body["release_code"])

    def test_separate_files_duplicate_and_current_receipt_confirmation(self):
        crew, phone = self.team("가상 회수 A팀")
        receipts = [self.request()[0] for _ in range(2)]
        self.assertEqual(self.summary()["result_recovery"], [])
        batch = self.plan(DAY, crew, *receipts)
        self.assertEqual(self.team_row(crew)["receipt_status"], "UNSENT")
        bundle, stops, code = self.send(DAY, batch, phone, confirmed=False)
        row = self.team_row(crew)
        self.assertEqual((row["receipt_status"], row["stage"], row["missing"]), ("UNCONFIRMED", "WAITING", 2))
        first = self.event(DAY, phone, stops[0], body={"outcome": "PARTIAL"})
        raw, applied = self.upload(DAY, phone, first, channel="QR")
        self.assertEqual(applied["applied"], 1)
        row = self.team_row(crew)
        self.assertEqual((row["receipt_status"], row["stage"], row["applied"], row["missing"], row["last_applied_at"]),
                         ("UNCONFIRMED", "PARTIAL", 1, 1, DAY + "T01:00:00Z"))
        self.assertTrue(S.import_result(self.con, raw)["duplicate_file"])
        self.assertEqual(self.upload(DAY, phone, first, stamp=DAY + "T02:00:00Z")[1]["skipped_duplicate"], 1)
        self.assertEqual(self.team_row(crew)["last_applied_at"], DAY + "T01:00:00Z")
        self.assertIsNone(C.one(self.con, "SELECT receipt_confirmed_at FROM transfer_bundle WHERE id=?", (bundle["bundle_id"],))["receipt_confirmed_at"])
        S.confirm_receipt(self.con, bundle["bundle_id"], code)
        self.upload(DAY, phone, self.event(DAY, phone, stops[1]), stamp=DAY + "T02:10:00Z")
        row = self.team_row(crew)
        self.assertEqual((row["receipt_status"], row["stage"], row["applied"], row["missing"], row["last_applied_at"]),
                         ("CONFIRMED", "COMPLETE", 2, 0, DAY + "T02:10:00Z"))
        self.assertEqual(self.summary()["crews_no_result"], [])
        self.send(DAY, batch, phone, confirmed=False, at="02:20")
        row = self.team_row(crew)
        self.assertEqual((row["receipt_status"], row["stage"], row["last_applied_at"]),
                         ("UNCONFIRMED", "COMPLETE", DAY + "T02:10:00Z"))
        replacement = Phone(S.registration_text(self.con))
        dev = S.register_device(self.con, replacement.code(), "가상 교체 단말", confirm=True)["device_id"]
        S.save_crew(self.con, {"id": crew, "name": "가상 회수 A팀", "device_id": dev})
        row = self.team_row(crew)
        self.assertEqual((row["receipt_status"], row["applied"]), ("UNSENT", 2),
                         "교체 단말의 수신 상태와 이전 단말에서 실제 반영한 결과를 분리")

    def test_results_applied_after_close_mark_each_closed_day_once(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        peer_sync.configure(self.con, {"enabled": True, "label": "가상 동 PC", "scope": "충장동", "host": "127.0.0.1", "port": port})
        self.receive_collection_stock()
        crew, phone = self.team("가상 늦은 결과 팀")
        _, stranger = self.team("가상 다른 팀")
        (late, line), (single, _), (many, extra) = (self.request() for _ in range(3))
        _, stops, _ = self.send(DAY, self.plan(DAY, crew, late, single, many), phone)
        stops = {s["request_id"]: s for s in stops}

        def edits(day=DAY):
            return [(e["request_id"], e["action"], e["reason"]) for e in S.day_summary(self.con, day)["post_close_edits"]]

        def shared(day=DAY):
            return next(d for d in peer_close.outbound(self.con, "*", want=[DAY, NEXT])["days"] if d["work_date"] == day)["state"]

        def visit(device, request, line_id, qty, at):
            stop = stops[request["id"]]
            return [self.event(DAY, device, stop, "ITEM_RESULT", {"line_id": line_id, "qty_confirmed": 3, "qty_collected": qty}, at=at),
                    self.event(DAY, device, stop, body={"outcome": "DONE" if qty == 3 else "PARTIAL", "labels_checked": True}, at=at)]

        S.close_day(self.con, DAY)
        self.assertEqual(S.get_request(self.con, late["id"])["planned_date"], NEXT)
        # 사진·연락만 온 파일은 그날 대장의 건수·수량·금액을 바꾸지 않는다.
        _, only_photo = self.upload(DAY, phone, self.event(DAY, phone, stops[late["id"]], "PHOTO_META", {
            "photo_id": str(uuid.uuid4()), "phase": "AFTER", "sha256": "0" * 64, "bytes": 10}))
        self.assertEqual((only_photo.get("closed_dates"), edits(), shared()), (None, [], "CLOSED"))

        done = visit(phone, late, line, 3, "00:40")
        data, result = self.upload(DAY, phone, *done)
        self.assertEqual(result.get("closed_dates"), [DAY])
        self.assertEqual(edits(), [(late["id"], "RESULT_LATE", "출처 휴대폰 결과")])
        self.assertEqual(shared(), "STALE", "예정일을 옮긴 뒤라 숫자가 같아도 다시 마감하게 한다")
        self.assertTrue(S.import_result(self.con, data)["duplicate_file"])
        self.assertNotIn("closed_dates", self.upload(DAY, phone, *done, stamp=DAY + "T02:00:00Z")[1])
        self.assertEqual(len(edits()), 1)

        # 다시 마감한 뒤의 정정은 실제 수거일과 예정일에 한 번씩 남긴다.
        S.close_day(self.con, DAY)
        S.close_day(self.con, NEXT)
        self.assertEqual((shared(), shared(NEXT)), ("CLOSED", "CLOSED"))
        result = self.upload(DAY, phone, *visit(phone, late, line, 2, "00:50"), stamp=DAY + "T03:00:00Z")[1]
        self.assertEqual(result["closed_dates"], [DAY, NEXT])
        self.assertEqual((len(edits()), edits(NEXT)), (2, [(late["id"], "RESULT_LATE", "출처 휴대폰 결과")]))
        self.assertEqual((shared(), shared(NEXT)), ("STALE", "STALE"))

        # 충돌함에서 반영할 때도 같다. 한 접수를 한꺼번에 반영하면 날짜마다 한 줄이다.
        one = visit(stranger, single, stops[single["id"]]["items"][0]["line_id"], 3, "01:00")
        rest = visit(stranger, many, extra, 3, "01:10")
        self.assertEqual(self.upload(DAY, stranger, *one, *rest, stamp=DAY + "T04:00:00Z")[1]["conflict"], 4)
        self.assertEqual(len(edits()), 2)
        first = self.post(f"conflicts/{one[0]['event_id']}", {"action": "APPLY", "reason": "가상 방문 확인"}, self.admin_cookie)[1]
        self.assertEqual(first, {"ok": True, "closed_dates": []}, "수거를 확정하기 전에는 그날 대장이 그대로다")
        second = self.post(f"conflicts/{one[1]['event_id']}", {"action": "APPLY", "reason": "가상 방문 확인"}, self.admin_cookie)[1]
        self.assertEqual(second, {"ok": True, "closed_dates": [DAY]})
        self.assertEqual(S.resolve_conflicts_bulk(self.con, "APPLY", "가상 일괄 확인", request_id=many["id"])["closed_dates"], [DAY])
        self.assertEqual(edits()[2:], [(single["id"], "RESULT_LATE", "가상 방문 확인"), (many["id"], "RESULT_LATE", "가상 일괄 확인")])

    def test_other_date_team_and_old_revision_do_not_prove_current_recovery(self):
        crew, phone = self.team("가상 날짜·회차 팀")
        foreign, other = self.team("가상 다른 팀")
        r, _ = self.request()
        distant, _ = self.request()
        old = self.plan(DAY, crew, r)
        _, old_stops, _ = self.send(DAY, old, phone)
        current = self.plan(DAY, crew, r, at="00:20")
        _, stops, _ = self.send(DAY, current, phone, confirmed=False, at="00:25")
        other_date = self.plan(NEXT, crew, distant)
        _, distant_stops, _ = self.send(NEXT, other_date, phone)
        self.plan(DAY, foreign, self.request()[0])
        self.upload(NEXT, phone, self.event(NEXT, phone, distant_stops[0]))
        foreign_event = self.event(DAY, other, stops[0], "ATTEMPT")
        _, wrong_team = self.upload(DAY, other, foreign_event)
        self.assertEqual(wrong_team["conflict"], 1)
        _, old_applied = self.upload(DAY, phone, self.event(DAY, phone, old_stops[0], body={"outcome": "PARTIAL"}))
        self.assertEqual(old_applied["applied"], 1, "같은 팀의 옛 갱신본은 기존 규칙으로 반영")
        self.assertEqual(S.get_request(self.con, r["id"])["status"], "PARTIAL")
        row = self.team_row(crew)
        # 옛 갱신본의 결과는 '이번 갱신본 반영'으로 세지 않는다. 다만 새 목록 뒤에 반영됐으므로 더 기다릴 결과도 없다.
        self.assertEqual((row["assign_ver"], row["receipt_status"], row["applied"], row["earlier"], row["missing"]), (2, "UNCONFIRMED", 0, 1, 0))
        self.assertEqual(row["last_applied_at"], DAY + "T01:00:00Z", "마지막 관련 반영 시각에는 앞 갱신본의 반영도 보인다")
        self.assertEqual(self.team_row(crew, NEXT)["applied"], 1)
        self.assertEqual(self.team_row(foreign)["receipt_status"], "UNSENT")
        S.resolve_conflict(self.con, foreign_event["event_id"], "APPLY", "가상 다른 팀 결과 수동 반영")
        self.assertEqual(self.team_row(crew)["applied"], 0, "수동 반영도 출처 일치가 필요")
        _, wrong_date = self.upload(NEXT, phone, self.event(DAY, phone, stops[0]))
        self.assertEqual(wrong_date["applied"], 1, "기존 결과 반영 규칙은 그대로 둔다")
        self.assertEqual(self.team_row(crew)["applied"], 0)

    def test_results_of_the_earlier_list_are_not_reported_missing_after_a_second_list(self):
        """일하는 중에 목록을 한 번 더 보낸 날: 1차 목록으로 끝낸 곳의 결과를 다 받았으면 미회수가 아니다."""
        crew, phone = self.team("가상 두 번 받은 팀")
        done, waiting, added = (self.request()[0] for _ in range(3))
        first = self.plan(DAY, crew, done, waiting)
        _, stops, _ = self.send(DAY, first, phone)
        finished = self.event(DAY, phone, stops[0], at="00:18")
        second = self.plan(DAY, crew, done, waiting, added, at="00:20")
        self.send(DAY, second, phone, at="00:25")
        self.assertEqual(self.team_row(crew)["missing"], 3, "아직 아무 결과도 가져오지 않음")
        self.assertEqual(self.upload(DAY, phone, finished)[1]["applied"], 1)
        row = self.team_row(crew)
        self.assertEqual((row["assign_ver"], row["applied"], row["earlier"], row["missing"], row["stage"]), (2, 0, 1, 2, "PARTIAL"))
        self.assertEqual({x["id"] for x in self.summary()["no_result"]}, {waiting["id"], added["id"]})

    def test_earlier_result_counts_across_several_lists_but_not_from_another_team(self):
        crew, phone = self.team("가상 세 번 받은 팀")
        other, _ = self.team("가상 넘겨받은 팀")
        stays, moves = (self.request()[0] for _ in range(2))
        _, stops, _ = self.send(DAY, self.plan(DAY, crew, stays, moves), phone)
        events = [self.event(DAY, phone, s, at="00:18") for s in stops]
        self.send(DAY, self.plan(DAY, crew, stays, moves, at="00:20"), phone, at="00:21")
        self.send(DAY, self.plan(DAY, crew, stays, at="00:30"), phone, at="00:31")
        self.plan(DAY, other, moves, at="00:32")
        self.upload(DAY, phone, *events)
        self.assertEqual((self.team_row(crew)["earlier"], self.team_row(crew)["missing"]), (1, 0))
        self.assertEqual((self.team_row(other)["earlier"], self.team_row(other)["missing"]), (0, 1), "다른 팀이 가져간 접수의 결과로 치지 않는다")

    def test_result_applied_before_the_new_list_is_a_revisit_and_still_awaited(self):
        crew, phone = self.team("가상 같은 날 재방문 팀")
        r, _ = self.request()
        first = self.plan(DAY, crew, r)
        _, stops, _ = self.send(DAY, first, phone)
        self.upload(DAY, phone, self.event(DAY, phone, stops[0], body={"outcome": "NOT_COLLECTED"}))
        second = self.plan(DAY, crew, r, at="02:00")
        self.send(DAY, second, phone, at="02:05")
        row = self.team_row(crew)
        self.assertEqual((row["earlier"], row["missing"]), (0, 1), "오전 결과가 오후 재방문의 결과를 대신하지 않는다")

    def late_visit(self, name="가상 늦은 결과 팀"):
        """전날 목록으로 간 접수를 다음 날 배정에 다시 넣은 상태. 전날 결과는 아직 가져오지 않았다."""
        crew, phone = self.team(name)
        late, stay = (self.request()[0] for _ in range(2))
        _, stops, _ = self.send(DAY, self.plan(DAY, crew, late), phone)
        S.reschedule_requests(self.con, [late["id"]], NEXT, "OTHER", "가상 다음 날로 옮김")
        current = self.plan(NEXT, crew, late, stay)
        self.send(NEXT, current, phone, confirmed=False)
        return crew, phone, late, stay, stops[0], current

    def next_list(self, phone, batch, at="02:00"):
        return [s["request_id"] for s in self.send(NEXT, batch, phone, at=at)[1]]

    def next_card(self, batch):
        code, batches = self.get(f"batches?date={NEXT}&for_send=1", self.admin_cookie)
        self.assertEqual(code, 200)
        return next(b for b in batches if b["id"] == batch["batch_id"])

    def test_pickup_finished_on_another_day_leaves_the_new_list(self):
        """전날 결과가 늦게 와 이미 끝난 접수를 오늘 목록에 '방문 전'으로 다시 싣지 않고, 오늘 미회수로도 세지 않는다."""
        crew, phone, late, stay, stop, current = self.late_visit()
        self.assertEqual(self.team_row(crew, NEXT)["missing"], 2)
        self.upload(DAY, phone, self.event(DAY, phone, stop), stamp=NEXT + "T00:30:00Z")
        row = self.team_row(crew, NEXT)
        self.assertEqual((row["total"], row["missing"], self.team_row(crew)["applied"]), (1, 1, 1))
        self.assertEqual([x["id"] for x in self.summary(NEXT)["no_result"]], [stay["id"]])
        self.assertEqual(S.get_request(self.con, late["id"])["status"], "DONE")
        self.assertEqual([s["request_id"] for s in self.next_card(current)["stops"]], [stay["id"]])
        self.assertEqual([s["request_id"] for s in S.dispatch_sheet(self.con, current["batch_id"])["stops"]], [stay["id"]])
        self.assertEqual(self.next_list(phone, current), [stay["id"]])

    def test_pickup_finished_elsewhere_is_recognized_without_trusting_one_clue(self):
        with self.subTest("새 목록을 받은 뒤 전날 기록을 다시 보냄"):
            _, phone, _, stay, stop, current = self.late_visit("가상 다시 보낸 팀")
            self.upload(NEXT, phone, self.event(DAY, phone, stop), stamp=NEXT + "T00:30:00Z")
            self.assertEqual(self.next_list(phone, current), [stay["id"]])
        with self.subTest("전날 목록을 다음 날 아침까지 돌고 보냄"):
            _, phone, _, stay, stop, current = self.late_visit()
            self.upload(DAY, phone, self.event(NEXT, phone, stop), stamp=NEXT + "T01:30:00Z")
            self.assertEqual(self.next_list(phone, current), [stay["id"]])
        with self.subTest("PC 직접 수거: 실제 수거일이 이날인 것만 이 배정에서 끝난 곳"):
            self.receive_collection_stock()
            crew, _ = self.team("가상 직접 입력 팀")
            before, today = (self.request()[0] for _ in range(2))
            current = self.plan(NEXT, crew, before, today)
            for r, day in ((before, DAY), (today, NEXT)):
                req = S.get_request(self.con, r["id"])
                save_pc_collection(self.con, r["id"], {"req_ver": req["req_ver"], "basis": req["collection"]["basis"], "labels_checked": True,
                    "collected_on": day, "items": [{"line_id": req["items"][0]["line_id"], "qty": 3}], "client_req_id": str(uuid.uuid4())})
            self.assertEqual([s["request_id"] for s in self.next_card(current)["stops"]], [today["id"]])
        with self.subTest("앞서 맡았던 다른 팀의 결과를 사무실이 반영"):
            _, before = self.team("가상 앞 팀")
            crew, phone = self.team("가상 넘겨받은 팀")
            moved, stay = (self.request()[0] for _ in range(2))
            current = self.plan(NEXT, crew, moved, stay)
            _, stops, _ = self.send(NEXT, current, phone)
            result = self.event(NEXT, before, stops[0])
            self.assertEqual(self.upload(NEXT, before, result)[1]["conflict"], 1)
            S.resolve_conflict(self.con, result["event_id"], "APPLY", "가상 실제 수거 확인")
            self.assertEqual(self.next_list(phone, current), [stay["id"]])

    def test_resend_is_not_asked_after_this_lists_own_results(self):
        """목록대로 수거한 결과를 반영한 것은 다시 보낼 까닭이 아니다. 아직 갈 곳이나 다른 날 끝난 곳이 바뀌면 다시 보내야 한다."""
        crew, phone = self.team("가상 재전송 팀")
        done, partial, waiting = (self.request()[0] for _ in range(3))
        batch = self.plan(NEXT, crew, done, partial, waiting)
        _, stops, _ = self.send(NEXT, batch, phone)
        with patch("dgpc.derive.now", return_value=NEXT + "T00:16:00Z"):
            self.upload(NEXT, phone, self.event(NEXT, phone, stops[0]), self.event(NEXT, phone, stops[1], body={"outcome": "PARTIAL"}))
        self.assertEqual(S.get_request(self.con, done["id"])["status"], "DONE")
        self.assertFalse(self.next_card(batch)["resend_needed"])
        finance.set_reduction(self.con, waiting["id"], {"reduction_code": finance.reductions(self.con)[0]["code"], "reduction_proof": "서류 확인", "reduction_checker": "가상 담당"})
        self.assertTrue(self.next_card(batch)["resend_needed"], "아직 가지 않은 곳의 감면이 바뀜")
        with self.subTest("목록이 나간 뒤 전날 결과로 끝난 곳"):
            _, other_phone, _, _, stop, current = self.late_visit()
            self.assertFalse(self.next_card(current)["resend_needed"])
            self.upload(DAY, other_phone, self.event(DAY, other_phone, stop), stamp=NEXT + "T00:30:00Z")
            self.assertTrue(self.next_card(current)["resend_needed"])
            self.next_list(other_phone, current)
            self.assertFalse(self.next_card(current)["resend_needed"])

    def test_unfinished_late_result_stays_today_unless_it_moved_to_another_day(self):
        later = "2026-01-08"
        crew, phone, late, stay, stop, current = self.late_visit()
        self.upload(DAY, phone, self.event(DAY, phone, stop, body={"outcome": "NOT_COLLECTED"}), stamp=NEXT + "T00:30:00Z")
        self.assertEqual(self.next_list(phone, current), [late["id"], stay["id"]], "남은 물건이 있으면 오늘 다시 간다")
        with self.subTest("전날 휴대폰에서 다른 날로 약속"):
            self.upload(DAY, phone, self.event(DAY, phone, stop, "REVISIT_APPT", {"date": later}), stamp=NEXT + "T00:40:00Z")
            self.assertEqual(S.get_request(self.con, late["id"])["planned_date"], later)
            self.assertEqual(self.next_list(phone, current), [stay["id"]])
        with self.subTest("재방문으로 다시 배정했다가 사무실이 예정일을 바꿈"):
            other, _ = self.request()
            again = self.plan(later, crew, late, other)
            S.reschedule_requests(self.con, [late["id"]], NEXT, "OTHER", "가상 일정 변경")
            self.assertEqual(S.get_request(self.con, late["id"])["status"], "NOT_COLLECTED")
            self.assertEqual([s["request_id"] for s in S.build_daylist(self.con, again["batch_id"])[0]["stops"]], [other["id"]])

    def test_only_a_visit_reassigned_after_its_result_is_marked_for_the_phone(self):
        """휴대폰은 결과 반영 뒤 다시 배차한 곳만 이름·주소를 다시 보인다. 구분은 PC만 할 수 있으므로 목록에 표시를 싣는다."""
        crew, phone = self.team("가상 재배차 팀")
        again, ended, done, fresh = (self.request()[0] for _ in range(4))
        batch = self.plan(DAY, crew, again, ended, done, fresh)

        def marks(batch, day=DAY, phone=phone):
            _, stops, _ = self.send(day, batch, phone, confirmed=False, at="03:00")
            return {s["request_id"]: (s.get("redispatched"), s.get("finished")) for s in stops}

        def visit(stop, outcome, collected=0, at="00:40", day=DAY):
            line = {"line_id": stop["items"][0]["line_id"], "qty_confirmed": 3, "qty_collected": collected, "reason": ""}
            events = [self.event(day, phone, stop, "ITEM_RESULT", line, at=at), self.event(day, phone, stop, body={"outcome": outcome}, at=at)]
            return events, events[-1]["event_id"][:8]

        _, stops, _ = self.send(DAY, batch, phone)
        self.assertEqual(set(marks(batch).values()), {(None, None)})
        first, first_id = visit(stops[0], "PARTIAL", 1)
        self.upload(DAY, phone, *first, *visit(stops[1], "NOT_COLLECTED")[0], *visit(stops[2], "DONE", 3)[0])
        self.assertEqual(marks(batch), {again["id"]: (None, None), ended["id"]: (None, None), done["id"]: (None, True), fresh["id"]: (None, None)},
                         "이 배정에서 끝난 곳을 그냥 다시 실은 것은 재배차가 아니다")

        batch = self.plan(DAY, crew, again, fresh, at="02:10")
        self.assertEqual(marks(batch), {again["id"]: (first_id, None), fresh["id"]: (None, None)})
        edited = S.edit_assignment(self.con, DAY, "reorder", {"crew_id": crew, "order": [fresh["id"], again["id"]]})["batches"][0]
        self.assertEqual(marks(edited)[again["id"]], (first_id, None), "순서만 바꾼 갱신본에도 남는다")
        with self.subTest("새로 등록한 휴대폰에도 앞 결과를 알려 준다"):
            other = Phone(S.registration_text(self.con))
            old = C.one(self.con, "SELECT device_id FROM crew WHERE id=?", (crew,))["device_id"]
            device = S.register_device(self.con, other.code(), "가상 바꾼 휴대폰", confirm=True)["device_id"]
            S.save_crew(self.con, {"id": crew, "name": "가상 재배차 팀", "device_id": device})
            self.assertEqual(marks(edited, phone=other)[again["id"]], (first_id, None))
            S.save_crew(self.con, {"id": crew, "name": "가상 재배차 팀", "device_id": old})

        _, stops, _ = self.send(DAY, edited, phone, at="03:05")
        item = next(s for s in stops if s["request_id"] == again["id"])["items"][0]
        self.assertEqual((item["qty"], item["prior_collected"]), (3, 1))
        second, second_id = visit(next(s for s in stops if s["request_id"] == again["id"]), "NOT_COLLECTED", 1, at="03:10")
        self.upload(DAY, phone, *second, stamp=DAY + "T03:20:00Z")
        self.assertEqual(marks(edited)[again["id"]], (None, None), "새 결과가 반영되면 표시를 뺀다")
        later = self.plan(DAY, crew, again, fresh, at="04:00")
        self.assertEqual(marks(later)[again["id"]], (second_id, None))

        with self.subTest("다른 날 다시 가는 곳은 새 날짜 목록이라 표시가 필요 없다"):
            S.reschedule_requests(self.con, [again["id"]], NEXT, "OTHER", "가상 다음 날")
            self.assertEqual(marks(self.plan(NEXT, crew, again), NEXT), {again["id"]: (None, None)})

    def test_pickup_finished_by_this_list_stays_for_same_day_refresh(self):
        """이 배정의 기록이 있는 휴대폰에서 끝난 곳이 '목록에서 제외됨'으로 바뀌지 않아야 한다."""
        crew, phone = self.team("가상 같은 날 갱신 팀")
        first, second, evening, stay = (self.request()[0] for _ in range(4))
        batch = self.plan(NEXT, crew, first, second, evening, stay)
        # 전날 저녁에 받은 목록으로 그날 밤에 바로 수거한 곳도 이 배정의 결과다.
        with patch("dgpc.assign.now", return_value=DAY + "T09:00:00Z"):
            _, payload, _ = phone.receive(S.make_bundle(self.con, batch["batch_id"])["frames"])
        by_id = {s["request_id"]: s for s in payload["stops"]}
        self.upload(NEXT, phone, self.event(DAY, phone, by_id[evening["id"]], at="10:00"), self.event(NEXT, phone, by_id[first["id"]]))
        self.assertEqual(self.next_list(phone, batch), [first["id"], second["id"], evening["id"], stay["id"]])
        # 앞 갱신본으로 끝낸 결과가 새 갱신본 뒤에 들어온 경우
        latest = self.plan(NEXT, crew, second, stay, at="02:10")
        self.upload(NEXT, phone, self.event(NEXT, phone, by_id[second["id"]], at="02:05"), stamp=NEXT + "T02:20:00Z")
        self.assertEqual(self.next_list(phone, latest, at="02:30"), [second["id"], stay["id"]])
        # 이 목록으로 방문해 다른 날로 약속한 곳도 약속 기록을 가진 휴대폰에 그대로 둔다.
        self.upload(NEXT, phone, self.event(NEXT, phone, by_id[stay["id"]], at="02:35", body={"outcome": "ON_HOLD"}),
                    self.event(NEXT, phone, by_id[stay["id"]], "REVISIT_APPT", {"date": "2026-01-08"}, at="02:35"), stamp=NEXT + "T02:40:00Z")
        self.assertEqual(self.next_list(phone, latest, at="02:50"), [second["id"], stay["id"]])

    def test_cancelled_request_collected_by_phone_is_listed_at_closing(self):
        """목록을 보낸 뒤 취소된 접수를 수거해 온 경우: 충돌함에서 반영하면 취소는 그대로 두고 마감 점검에 드러낸다."""
        self.receive_collection_stock()
        crew, phone = self.team("가상 취소 수거 팀")
        r, line = self.request()
        untouched, _ = self.request()
        batch = self.plan(DAY, crew, r, untouched)
        _, stops, _ = self.send(DAY, batch, phone)
        for x in (r, untouched):
            S.cancel_request(self.con, x["id"], code="RESIDENT")
        self.assertEqual(self.summary()["cancelled_collected"], [])
        events = [self.event(DAY, phone, stops[0], "ITEM_RESULT", {"line_id": line, "qty_confirmed": 3, "qty_collected": 2}),
                  self.event(DAY, phone, stops[0], body={"outcome": "PARTIAL", "labels_checked": True})]
        self.assertEqual(self.upload(DAY, phone, *events)[1]["conflict"], 2)
        for e in events:
            S.resolve_conflict(self.con, e["event_id"], "APPLY", "가상 실제 수거 확인")
        self.assertEqual(S.get_request(self.con, r["id"])["status"], "CANCELLED", "취소 기록은 바꾸지 않는다")
        found, = self.summary()["cancelled_collected"]
        price = r["items"][0]["unit_price"]
        self.assertEqual((found["id"], found["qty"], found["amount"], found["paid"]), (r["id"], 2, price * 2, 0))
        S.close_day(self.con, DAY)
        saved = self.con.execute("SELECT json_extract(summary_json,'$.cancelled_collected') FROM day_close_log").fetchone()[0]
        self.assertEqual(saved, 1, "회차 요약에는 건수만 남긴다")
        self.assertEqual(S.get_request(self.con, r["id"])["status"], "CANCELLED")

    def test_conflict_box_names_the_item_of_each_record(self):
        crew, phone = self.team("가상 충돌 팀")
        r, line = self.request()
        _, stops, _ = self.send(DAY, self.plan(DAY, crew, r), phone)
        S.cancel_request(self.con, r["id"], code="RESIDENT")
        added = str(uuid.uuid4())
        events = [self.event(DAY, phone, stops[0], "FIELD_ITEM_ADD", {"line_id": added, "name": "가상 안마기", "spec": "큰 것", "qty": 1}),
                  self.event(DAY, phone, stops[0], "ITEM_RESULT", {"line_id": line, "qty_confirmed": 3, "qty_collected": 3}),
                  self.event(DAY, phone, stops[0], "ITEM_RESULT", {"line_id": added, "qty_confirmed": 1, "qty_collected": 1}),
                  self.event(DAY, phone, stops[0], "ITEM_RESULT", {"line_id": "없는 줄", "qty_confirmed": 1, "qty_collected": 1}),
                  self.event(DAY, phone, stops[0])]
        self.assertEqual(self.upload(DAY, phone, *events)[1]["conflict"], 5)
        code, conflicts = self.get("conflicts", self.admin_cookie)
        self.assertEqual(code, 200)
        names = {c["event_id"]: c["line_name"] for c in conflicts}
        item = r["items"][0]
        self.assertEqual([names[e["event_id"]] for e in events],
                         ["가상 안마기 큰 것", f"{item['name']} {item['spec']}", "가상 안마기 큰 것", "", ""])

    def test_closed_round_lists_what_it_carried_for_the_lead(self):
        crew, _ = self.team("가상 이월 팀")
        r, _ = self.request()
        self.plan(DAY, crew, r)
        before = self.summary()["carry"]
        self.assertEqual([x["id"] for x in before], [r["id"]])
        S.close_day(self.con, DAY)
        pw = "team-fixture-password-123"
        S.create_user(self.con, "recovery_lead", "가상 팀장", "LEAD", pw)
        S.create_user(self.con, "recovery_crew", "가상 수거팀", "FIELD", pw, crew_id=crew)
        day = self.summary(cookie=self.login("recovery_lead", pw))
        self.assertEqual(day["carry"], [], "이미 옮겨서 앞으로 옮길 접수는 없다")
        self.assertEqual(day["closes"][-1]["carried"], 1)
        self.assertEqual(day["closes"][-1]["carried_items"],
                         [{"id": r["id"], "receipt_no": r["receipt_no"], "name": r["name"], "dong": r["dong"], "kind": before[0]["kind"], "to": before[0]["to"]}])
        field = self.summary(cookie=self.login("recovery_crew", pw))
        self.assertNotIn("carried_items", field["closes"][-1], "수거팀 계정에는 다른 팀 접수가 섞인 이월 목록을 주지 않는다")

    def test_item_only_conflict_manual_resolution_and_pc_entry(self):
        self.receive_collection_stock()
        crew, phone = self.team("가상 수동 반영 팀")
        a, line = self.request()
        b, _ = self.request()
        c, _ = self.request()
        batch = self.plan(DAY, crew, a, b, c)
        _, stops, _ = self.send(DAY, batch, phone)
        self.upload(DAY, phone, self.event(DAY, phone, stops[0], "ITEM_RESULT", {"line_id": line, "qty_confirmed": 3, "qty_collected": 1}))
        # PC 직접 수거는 팀 단말 결과와 별도 집계하고, 개별 접수의 결과 대기에서 제외한다.
        req = S.get_request(self.con, b["id"])
        with patch("dgpc.core.now", return_value=DAY + "T00:50:00Z"):
            save_pc_collection(self.con, b["id"], {"req_ver": req["req_ver"], "basis": req["collection"]["basis"], "labels_checked": True,
                "collected_on": DAY, "items": [{"line_id": req["items"][0]["line_id"], "qty": 3}],
                "client_req_id": str(uuid.uuid4())})
        conflict = self.event(DAY, phone, stops[1])
        _, result = self.upload(DAY, phone, conflict)
        self.assertEqual(result["conflict"], 1)
        row = self.team_row(crew)
        self.assertEqual((row["applied"], row["pc"], row["missing"], row["last_applied_at"]), (0, 1, 2, DAY + "T00:50:00Z"))
        S.resolve_conflict(self.con, conflict["event_id"], "REJECT", "가상 거부")
        self.assertEqual(self.team_row(crew)["missing"], 2)
        # 현재 회차와 일치하는 충돌은 실제 수동 반영된 뒤에만 센다.
        self.con.execute("UPDATE request SET status='CANCELLED' WHERE id=?", (c["id"],))
        manual = self.event(DAY, phone, stops[2])
        self.assertEqual(self.upload(DAY, phone, manual)[1]["conflict"], 1)
        self.con.execute("UPDATE request SET status='ASSIGNED' WHERE id=?", (c["id"],))
        with patch("dgpc.results.now", return_value=DAY + "T03:00:00Z"):
            S.resolve_conflict(self.con, manual["event_id"], "APPLY", "가상 실제 결과 확인")
        self.assertEqual((self.team_row(crew)["applied"], self.team_row(crew)["last_applied_at"]), (1, DAY + "T03:00:00Z"))

    def test_revisit_carry_and_team_scope(self):
        crew, phone = self.team("가상 재방문 팀")
        another, _ = self.team("가상 비공개 팀")
        r, _ = self.request()
        outstanding, _ = self.request()
        self.plan(DAY, another, self.request()[0])
        batch = self.plan(DAY, crew, r, outstanding)
        _, stops, _ = self.send(DAY, batch, phone)
        result = self.event(DAY, phone, stops[0], body={"outcome": "NOT_COLLECTED"})
        revisit = self.event(DAY, phone, stops[0], "REVISIT_APPT", {"date": NEXT})
        self.upload(DAY, phone, result, revisit)
        self.assertEqual(self.team_row(crew)["applied"], 1)
        after_close = S.close_day(self.con, DAY)
        self.assertEqual([x["id"] for x in after_close["carried"] if x["id"] in {r["id"], outstanding["id"]}], [outstanding["id"]])
        self.assertTrue(any("가상 재방문 팀" in w for w in after_close["warnings"]))
        self.assertEqual(self.team_row(crew)["missing"], 1)
        next_batch = self.plan(NEXT, crew, r)
        _, next_stops, _ = self.send(NEXT, next_batch, phone)
        self.assertEqual(self.team_row(crew, NEXT)["missing"], 1)
        self.upload(NEXT, phone, self.event(NEXT, phone, next_stops[0]))
        self.assertEqual(self.team_row(crew, NEXT)["applied"], 1)
        pw = "team-fixture-password-123"
        S.create_user(self.con, "recovery_field", "가상 수거팀", "FIELD", pw, crew_id=crew)
        field = self.login("recovery_field", pw)
        self.assertEqual([row["crew_id"] for row in self.summary(cookie=field)["result_recovery"]], [crew])
        dong = C.one(self.con, "SELECT id FROM dong WHERE name='충장동'")["id"]
        S.create_user(self.con, "recovery_dong", "가상 동 담당", "DONG", pw, dong_ids=[dong])
        self.assertEqual(self.get(f"close?date={DAY}", self.login("recovery_dong", pw))[0], 403)

    def test_entry_for_a_visit_carried_by_the_close_reaches_the_team_that_went(self):
        """마감으로 이월된 접수를 사무실이 실제 수거일로 입력하면, 그날 배차의 미회수에서 빠진다."""
        self.receive_collection_stock()
        crew, phone = self.team("가상 이월 입력 팀")
        next_crew, _ = self.team("가상 다음 날 팀")
        entered, partial, silent = (self.request()[0] for _ in range(3))
        self.plan(DAY, crew, entered, partial)
        self.send(DAY, self.plan(DAY, crew, entered, partial, silent, at="00:12"), phone)
        self.assertEqual(len(S.close_day(self.con, DAY)["carried"]), 3)
        self.assertEqual(self.team_row(crew)["missing"], 3)
        moved = S.get_request(self.con, partial["id"])["planned_date"]
        self.plan(moved, next_crew, entered, partial)  # 이월한 날 다른 팀에 다시 배정한 뒤 입력해도 간 팀의 결과다.

        def enter(r, qty):
            req = S.get_request(self.con, r["id"])
            save_pc_collection(self.con, r["id"], {"req_ver": req["req_ver"], "basis": req["collection"]["basis"], "labels_checked": True,
                "collected_on": DAY, "reason": "가상 늦은 입력", "items": [{"line_id": req["items"][0]["line_id"], "qty": qty}],
                "client_req_id": str(uuid.uuid4())})
        enter(entered, 3)
        row = self.team_row(crew)
        self.assertEqual((row["total"], row["pc"], row["missing"], row["stage"]), (3, 1, 2, "PARTIAL"))
        enter(partial, 1)
        row = self.team_row(crew)
        self.assertEqual((row["pc"], row["missing"]), (2, 1), "일부만 수거했어도 그날 방문의 결과는 들어왔다")
        self.assertEqual([x["id"] for x in self.summary()["no_result"]], [silent["id"]])
        # 이월한 날에는 끝난 접수를 기다리지 않고, 남은 수량이 있는 접수만 기다린다.
        self.assertEqual([x["id"] for x in self.summary(moved)["no_result"]], [partial["id"]])

    def test_legacy_evidence_and_reused_date_version_without_separate_proof(self):
        crew, phone = self.team("가상 출처 확인 팀")
        r, _ = self.request()
        first = self.plan(DAY, crew, r)
        _, stops, _ = self.send(DAY, first, phone)
        event = self.event(DAY, phone, stops[0], body={"outcome": "NOT_COLLECTED"})
        old_package = phone.seal({"schema": "dg.result/1", "events": [event]}, P.TYPE_RESULT)
        with patch("dgpc.results.now", return_value=DAY + "T01:00:00Z"):
            self.assertEqual(S.import_result(self.con, old_package)["applied"], 1)
        self.assertEqual(self.team_row(crew)["applied"], 1, "보존된 전송과 기록 시각으로 옛 반영을 확인")
        # 예정일을 따로 수정하지 않고 재배정하면 같은 접수 버전·갱신본 번호가 다른 날짜에 재사용될 수 있다.
        current = self.plan(NEXT, crew, r)
        _, latest_stops, _ = self.send(NEXT, current, phone)
        self.assertEqual((stops[0]["assign_ver"], stops[0]["req_ver"]),
                         (latest_stops[0]["assign_ver"], latest_stops[0]["req_ver"]))
        self.assertEqual(self.team_row(crew, NEXT)["uncertain"], 0, "다음 날 전송 전에 기록한 결과는 그날의 후보가 아님")
        self.upload(NEXT, phone, self.event(NEXT, phone, latest_stops[0]))
        row = self.team_row(crew, NEXT)
        self.assertEqual((row["applied"], row["missing"], row["uncertain"]), (0, 1, 1))
        self.assertEqual(S.get_request(self.con, r["id"])["status"], "DONE")

    def test_late_file_of_the_previous_team_never_overwrites_the_finished_result(self):
        """다른 팀이 끝낸 접수: 옛 팀의 늦은 파일은 충돌함으로 가고, 반영·거부는 담당자가 정한다."""
        self.receive_collection_stock()
        old, old_phone = self.team("가상 옛 팀")
        new, new_phone = self.team("가상 새 팀")
        (missed, a), (partial, b), (own, c) = (self.request() for _ in range(3))
        with C.tx(self.con):  # 옛 팀 휴대폰이 현장에서 접수한 건도 다른 팀이 끝냈으면 마찬가지다
            self.con.execute("UPDATE request SET origin_device=(SELECT device_id FROM crew WHERE id=?) WHERE id=?", (old, own["id"]))
        _, stops, _ = self.send(DAY, self.plan(DAY, old, missed, partial, own), old_phone)
        late = [self.event(DAY, old_phone, stops[0], "CONTACT", {"result": "NO_ANSWER"}, at="00:20"),
                *self.visit(DAY, old_phone, stops[0], a, 0, "NOT_COLLECTED", at="00:20"),
                self.event(DAY, old_phone, stops[0], "REVISIT_APPT", {"date": NEXT}, at="00:21"),
                *self.visit(DAY, old_phone, stops[1], b, 1, "PARTIAL", at="00:22"),
                *self.visit(DAY, old_phone, stops[2], c, 1, "PARTIAL", at="00:23")]
        for r in (missed, partial, own):
            S.edit_assignment(self.con, DAY, "move", {"request_id": r["id"], "to_crew_id": new})
        batch = next(x for x in S.current_assignment(self.con, DAY) if x["crew_id"] == new)
        _, moved, _ = self.send(DAY, batch, new_phone, at="00:30")
        done = [e for stop, line in zip(moved, (a, b, c)) for e in self.visit(DAY, new_phone, stop, line, 3, "DONE")]
        self.assertEqual(self.upload(DAY, new_phone, *done)[1]["applied"], 6)
        _, result = self.upload(DAY, old_phone, *late, stamp=DAY + "T02:00:00Z")
        self.assertEqual((result["applied"], result["conflict"], result["labels_voided"]), (1, 7, 0), "연락 기록만 그대로 반영")
        for r in (missed, partial, own):
            self.assertEqual(self.state(r), ("DONE", 3, 0))
            self.assertTrue(all("다른 팀(가상 새 팀)" in reason for reason in self.reasons(r)), self.reasons(r))
        self.assertEqual(S.get_request(self.con, missed["id"])["planned_date"], DAY)
        # 거부: 새 팀의 완료 그대로 / 반영: 담당자가 고른 옛 팀 기록이 현재 결과
        self.assertEqual(S.resolve_conflicts_bulk(self.con, "REJECT", "가상 새 팀이 수거함", request_id=missed["id"])["resolved"], 3)
        self.assertEqual(self.state(missed), ("DONE", 3, 0))
        self.assertEqual(len(S.resolve_conflicts_bulk(self.con, "APPLY", "가상 현장 확인", request_id=partial["id"])["failed"]), 2, "수량을 바꾸는 기록은 한꺼번에 반영하지 않는다")
        self.assertEqual(self.state(partial), ("DONE", 3, 0))
        for e in late[4:6]:  # 하나씩, 3개가 1개로 바뀌는 것을 확인하고
            S.resolve_conflict(self.con, e["event_id"], "APPLY", "가상 현장 확인", replace=True)
        self.assertEqual(self.state(partial), ("PARTIAL", 1, 2))
        # 담당자가 옛 팀 기록으로 정한 뒤에는 새 팀의 늦은 기록이 그 결정을 덮어쓰지 않는다. 기다리는 옛 팀 기록이 없으면 자기 팀이 낸 결과는 계속 고칠 수 있다
        S.resolve_conflicts_bulk(self.con, "REJECT", "가상 새 팀이 수거함", request_id=own["id"])
        fixed = self.upload(DAY, new_phone, *self.visit(DAY, new_phone, moved[1], b, 3, "DONE", at="02:10"),
                            *self.visit(DAY, new_phone, moved[2], c, 2, "PARTIAL", at="02:11"), stamp=DAY + "T02:20:00Z")[1]
        self.assertEqual((fixed["applied"], fixed["conflict"]), (2, 2))
        self.assertEqual((self.state(partial), self.state(own)), (("PARTIAL", 1, 2), ("PARTIAL", 2, 1)))

    def test_next_teams_result_is_applied_after_the_close_released_it(self):
        """앞 팀 결과 뒤에 새로 배차한 팀의 결과는, 그날을 먼저 마감해 배정이 풀렸어도 반영한다. 앞 팀이 뒤늦게 다시 보낸 것은 그대로 충돌함."""
        self.receive_collection_stock()
        first, first_phone = self.team("가상 앞 팀")
        second, second_phone = self.team("가상 다음 팀")
        (missed, a), (late, b), (full, c) = (self.request() for _ in range(3))
        _, stops, _ = self.send(DAY, self.plan(DAY, first, missed, late, full), first_phone)
        self.upload(DAY, first_phone, *self.visit(DAY, first_phone, stops[0], a, 0, "NOT_COLLECTED"))
        S.close_day(self.con, DAY)
        _, listed, _ = self.send(NEXT, self.plan(NEXT, second, missed, late, full), second_phone)
        # 앞 팀의 늦은 결과: 오늘 배정이 다른 팀이라 충돌함으로 가고, 담당자가 반영한다
        self.upload(DAY, first_phone, *self.visit(DAY, first_phone, stops[1], b, 1, "PARTIAL"), *self.visit(DAY, first_phone, stops[2], c, 3, "DONE"), stamp=NEXT + "T00:20:00Z")
        for r in (late, full):
            S.resolve_conflicts_bulk(self.con, "APPLY", "가상 어제 실제 수거", request_id=r["id"])
        S.close_day(self.con, NEXT)
        for r in (missed, late, full):
            self.assertIsNone(C.one(self.con, "SELECT batch_id FROM active_assignment WHERE request_id=?", (r["id"],)))
        got = [*self.visit(NEXT, second_phone, listed[0], a, 3, "DONE"), *self.visit(NEXT, second_phone, listed[1], b, 3, "DONE"),
               *self.visit(NEXT, second_phone, listed[2], c, 0, "NOT_COLLECTED")]
        _, result = self.upload(NEXT, second_phone, *got, stamp="2026-01-07T00:10:00Z")
        self.assertEqual((result["applied"], result["conflict"]), (4, 2), self.reasons(missed) + self.reasons(late))
        self.assertEqual((self.state(missed), self.state(late), self.state(full)), (("DONE", 3, 0),) * 3, "앞 팀이 이미 다 수거한 접수의 미수거만 충돌함")
        again = self.visit(DAY, first_phone, stops[0], a, 1, "PARTIAL", at="00:50")
        self.assertEqual(self.upload(DAY, first_phone, *again, stamp="2026-01-07T00:20:00Z")[1]["conflict"], 2)
        self.assertEqual(self.state(missed), ("DONE", 3, 0))

    def test_count_from_a_list_sent_before_the_earlier_pickup_is_reviewed(self):
        """휴대폰 수량은 목록에 실린 앞 수거분에서 이어 센 누계다. 앞 수거분을 반영하기 전에 보낸 목록으로 센 수량이 앞 수거분을 지우지 않는다."""
        self.receive_collection_stock()
        first, first_phone = self.team("가상 앞 팀")
        second, second_phone = self.team("가상 다음 팀")
        lines = [self.request() for _ in range(5)]
        (rest, a), (none, b), (every, c), (resent, d), (closed, e) = lines
        everyone = [r for r, _ in lines]
        _, stops, _ = self.send(DAY, self.plan(DAY, first, *everyone), first_phone)
        S.close_day(self.con, DAY)
        batch = self.plan(NEXT, second, *everyone)
        _, listed, _ = self.send(NEXT, batch, second_phone)
        late = [x for stop, (_, line) in zip(stops, lines) for x in self.visit(DAY, first_phone, stop, line, 1, "PARTIAL")]
        self.assertEqual(self.upload(DAY, first_phone, *late, stamp=NEXT + "T00:20:00Z")[1]["conflict"], 10)
        with patch("dgpc.results.now", return_value=NEXT + "T00:30:00Z"):
            for r in everyone:
                S.resolve_conflicts_bulk(self.con, "APPLY", "가상 어제 실제 수거", request_id=r["id"])
        self.assertEqual([self.state(r) for r in everyone], [("ASSIGNED", 1, 2)] * 5)
        # 옛 목록으로 센 수량: 남은 2개를 확인해 실음, 못 실음(0개)은 앞 1개를 지우므로 확인. 접수 수량 3개를 모두 실었다는 기록은 그대로 받는다
        got = [*self.visit(NEXT, second_phone, listed[0], a, 2, "DONE", confirmed=2), *self.visit(NEXT, second_phone, listed[1], b, 0, "NOT_COLLECTED"),
               *self.visit(NEXT, second_phone, listed[2], c, 3, "DONE")]
        _, result = self.upload(NEXT, second_phone, *got)
        self.assertEqual((result["applied"], result["conflict"], result["labels_voided"]), (2, 4, 0))
        self.assertEqual([self.state(r) for r in (rest, none, every)], [("ASSIGNED", 1, 2)] * 2 + [("DONE", 3, 0)])
        self.assertIn("앞서 수거한 1개", self.reasons(rest)[0])
        self.assertIn("수거 처리", self.reasons(rest)[0])
        # 안내대로: PC에 이번 수거 2개를 넣고 휴대폰 기록은 거부 → 어제 1개, 오늘 2개
        now = S.get_request(self.con, rest["id"])
        save_pc_collection(self.con, rest["id"], {"req_ver": now["req_ver"], "basis": now["collection"]["basis"], "labels_checked": True, "collected_on": NEXT,
                           "items": [{"line_id": a, "qty": 2}], "reason": "가상 실제 수거", "client_req_id": str(uuid.uuid4())})
        S.resolve_conflicts_bulk(self.con, "REJECT", "가상 PC에 입력함", request_id=rest["id"])
        self.assertEqual(self.state(rest), ("DONE", 3, 0))
        # 목록을 다시 보내면 앞 수거분이 실려 가므로 그대로 받는다
        _, again, _ = self.send(NEXT, batch, second_phone, at="02:00")
        stop = next(s for s in again if s["request_id"] == resent["id"])
        self.assertEqual(stop["items"][0]["prior_collected"], 1)
        _, result = self.upload(NEXT, second_phone, *self.visit(NEXT, second_phone, stop, d, 2, "PARTIAL", at="02:10"), stamp=NEXT + "T02:30:00Z")
        self.assertEqual((result["conflict"], self.state(resent)), (0, ("PARTIAL", 2, 1)))
        # 결과를 가져오기 전에 그날을 마감해 배정이 풀렸어도 같다
        S.close_day(self.con, NEXT)
        _, result = self.upload(NEXT, second_phone, *self.visit(NEXT, second_phone, listed[4], e, 2, "DONE", confirmed=2), stamp="2026-01-07T00:10:00Z")
        self.assertEqual((result["conflict"], self.state(closed)[1:]), (2, (1, 2)))

    def test_same_phones_count_from_a_list_sent_before_yesterdays_file(self):
        """같은 휴대폰도 어제 결과를 가져오기 전에 받은 오늘 목록에는 어제 수거분이 없다. 같은 날 이어 적은 수량은 그대로 받는다."""
        self.receive_collection_stock()
        crew, phone = self.team("가상 이어서 팀")
        (carried, a), (fresh, b) = (self.request() for _ in range(2))
        _, stops, _ = self.send(DAY, self.plan(DAY, crew, carried), phone)
        late = self.visit(DAY, phone, stops[0], a, 1, "PARTIAL")
        S.close_day(self.con, DAY)
        _, listed, _ = self.send(NEXT, self.plan(NEXT, crew, carried, fresh), phone)
        self.upload(DAY, phone, *late, stamp=NEXT + "T00:30:00Z")
        begun = self.item(NEXT, phone, listed[1], b, 1, at="00:35")
        self.upload(NEXT, phone, begun, stamp=NEXT + "T00:36:00Z")
        _, result = self.upload(NEXT, phone, *self.visit(NEXT, phone, listed[0], a, 2, "DONE", confirmed=2), *self.visit(NEXT, phone, listed[1], b, 2, "PARTIAL"))
        self.assertEqual((result["applied"], result["conflict"]), (2, 2))
        self.assertEqual((self.state(carried), self.state(fresh)), (("ASSIGNED", 1, 2), ("PARTIAL", 2, 1)))

    def test_count_waits_while_the_earlier_pickup_is_in_the_conflict_box(self):
        """앞 팀 수거분이 충돌함에서 기다리는 동안 온 다음 팀의 '완료'를 모자란 수량으로 닫지 않는다."""
        first_phone, second_phone, [(r, line)], stops, listed, _ = self.two_teams()
        self.upload(DAY, first_phone, *self.visit(DAY, first_phone, stops[0], line, 1, "PARTIAL"), stamp=NEXT + "T00:20:00Z")
        _, result = self.upload(NEXT, second_phone, *self.visit(NEXT, second_phone, listed[0], line, 2, "DONE", confirmed=2))
        self.assertEqual((result["applied"], result["conflict"], self.state(r)), (0, 2, ("ASSIGNED", 0, 3)))
        self.assertTrue(any("앞서 수거한 1개가 충돌함에서 기다림" in x for x in self.reasons(r)), self.reasons(r))
        # 한꺼번에 반영하면 앞 팀 것만 들어가고, 앞 수거분을 지우는 다음 팀 수량은 건너뛴다
        got = S.resolve_conflicts_bulk(self.con, "APPLY", "가상 확인", request_id=r["id"])
        self.assertEqual((got["resolved"], [f["kind"] for f in got["failed"]], self.state(r)), (2, ["ITEM_RESULT", "ATTEMPT"], ("ASSIGNED", 1, 2)), got)
        self.enter(r, line, 2, NEXT)
        S.resolve_conflicts_bulk(self.con, "REJECT", "가상 PC에 입력함", request_id=r["id"])
        self.assertEqual((self.state(r), S.get_request(self.con, r["id"])["state"]["fee"]["final"]), (("DONE", 3, 0), 45000))

    def test_showing_the_code_again_does_not_mean_the_phone_received_it(self):
        """PC에서 QR을 다시 띄우기만 하고 휴대폰이 받지 않았으면, 옛 목록으로 센 수량으로 본다."""
        first_phone, second_phone, lines, stops, listed, batch = self.two_teams(2)
        (rest, a), (none, b) = lines
        self.upload(DAY, first_phone, *[x for stop, (_, line) in zip(stops, lines) for x in self.visit(DAY, first_phone, stop, line, 1, "PARTIAL")], stamp=NEXT + "T00:20:00Z")
        with patch("dgpc.results.now", return_value=NEXT + "T00:30:00Z"):
            for r, _ in lines:
                S.resolve_conflicts_bulk(self.con, "APPLY", "가상 어제 실제 수거", request_id=r["id"])
        with patch("dgpc.assign.now", return_value=NEXT + "T00:35:00Z"):
            S.make_bundle(self.con, batch["batch_id"])
        _, result = self.upload(NEXT, second_phone, *self.visit(NEXT, second_phone, listed[0], a, 2, "DONE", confirmed=2, at="01:00"),
                                *self.visit(NEXT, second_phone, listed[1], b, 0, "NOT_COLLECTED", at="01:10"), stamp=NEXT + "T02:00:00Z")
        self.assertEqual((result["applied"], result["conflict"], result["labels_voided"]), (0, 4, 0))
        self.assertEqual([self.state(r) for r in (rest, none)], [("ASSIGNED", 1, 2)] * 2)

    def test_applying_a_late_file_does_not_replace_the_next_teams_count(self):
        """다음 팀 결과가 먼저 반영된 뒤 온 앞 팀 파일: 한꺼번에 반영하면 건너뛰고, 하나씩 할 때는 바뀔 숫자를 확인받는다.
        이미 완료로 닫힌 접수에도 충돌함에서 기다리는 수거분은 [수거 처리]로 더할 수 있다."""
        first_phone, second_phone, lines, stops, listed, _ = self.two_teams(3)
        (done, a), (part, b), (wrong, c) = lines
        self.upload(NEXT, second_phone, *self.visit(NEXT, second_phone, listed[0], a, 2, "DONE", confirmed=2),
                    *self.visit(NEXT, second_phone, listed[1], b, 2, "PARTIAL"), *self.visit(NEXT, second_phone, listed[2], c, 2, "PARTIAL"))
        closed_on = S.get_request(self.con, done["id"])["completed_at"]
        with self.assertRaisesRegex(C.UserError, "이미 모두 수거"):
            self.enter(done, a, 1, DAY, confirmed_qty=3)  # 기다리는 수거분이 없는 완료 접수는 그대로 막는다
        late = {r["id"]: self.visit(DAY, first_phone, stop, line, 1, "PARTIAL") for stop, (r, line) in zip(stops, lines)}
        self.upload(DAY, first_phone, *[x for events in late.values() for x in events], stamp=NEXT + "T05:30:00Z")
        for r in (done, part):
            got = S.resolve_conflicts_bulk(self.con, "APPLY", "가상 확인", request_id=r["id"])
            self.assertEqual([f["kind"] for f in got["failed"]], ["ITEM_RESULT", "ATTEMPT"])
            self.assertIn("수거 처리", got["failed"][0]["error"])
        self.assertEqual([self.state(r) for r in (done, part)], [("DONE", 2, 0), ("PARTIAL", 2, 1)], "앞 팀의 '일부 수거'만 따로 반영되지 않는다")
        with self.assertRaisesRegex(C.UserError, "늘린 만큼"):
            self.enter(done, a, 1, DAY, confirmed_qty=4)  # 완료된 접수를 다시 '일부 수거'로 되돌리는 입력은 받지 않는다
        self.enter(done, a, 1, DAY, confirmed_qty=3)
        self.enter(part, b, 1, DAY)
        for r in (done, part):
            S.resolve_conflicts_bulk(self.con, "REJECT", "가상 PC에 입력함", request_id=r["id"])
            self.assertEqual((self.state(r), S.get_request(self.con, r["id"])["state"]["fee"]["final"]), (("DONE", 3, 0), 45000))
        self.assertEqual(S.get_request(self.con, done["id"])["completed_at"], closed_on, "어제 수거분을 더해도 끝낸 날은 그대로다")
        # 다음 팀 수량이 잘못된 것이면 숫자를 확인하고 바꿀 수 있다
        path, body = f"conflicts/{late[wrong['id']][0]['event_id']}", {"action": "APPLY", "reason": "가상 다음 팀이 잘못 적음"}
        code, answer, _ = self.post(path, body, self.admin_cookie)
        self.assertEqual((code, answer["replace"], self.state(wrong)[1]), (409, {"from": 2, "to": 1}, 2))
        code, answer, _ = self.post(path, {**body, "replace": True}, self.admin_cookie)
        self.assertEqual((code, S.get_request(self.con, wrong["id"])["state"]["lines"][0]["qty_collected"]), (200, 1), answer)

    def test_same_phones_files_imported_in_reverse_order(self):
        """같은 휴대폰의 오늘 파일을 먼저 가져왔으면, 거기에 들어 있지 않은 어제 수거분은 충돌함에서 더하게 한다."""
        self.receive_collection_stock()
        crew, phone = self.team("가상 이어서 팀")
        r, line = self.request()
        _, stops, _ = self.send(DAY, self.plan(DAY, crew, r), phone)
        yesterday = self.visit(DAY, phone, stops[0], line, 1, "PARTIAL")
        S.close_day(self.con, DAY)
        _, listed, _ = self.send(NEXT, self.plan(NEXT, crew, r), phone)
        self.upload(NEXT, phone, *self.visit(NEXT, phone, listed[0], line, 2, "DONE", confirmed=2))
        _, result = self.upload(DAY, phone, *yesterday, stamp=NEXT + "T05:10:00Z")
        self.assertEqual((result["conflict"], self.state(r)[0]), (2, "DONE"))
        self.assertIn("수거 처리", self.reasons(r)[0])
        self.enter(r, line, 1, DAY, confirmed_qty=3)
        S.resolve_conflicts_bulk(self.con, "REJECT", "가상 PC에 입력함", request_id=r["id"])
        self.assertEqual(self.state(r), ("DONE", 3, 0))

    def test_counts_that_continue_from_what_the_phone_knows_are_applied(self):
        """괜한 충돌을 만들지 않는다: 나눠 누른 전량, 전날 저녁부터 이어 센 수량, 새 휴대폰에 백업을 복원해 이어 센 수량."""
        first_phone, second_phone, [(steps, a)], stops, listed, _ = self.two_teams()
        self.upload(DAY, first_phone, *self.visit(DAY, first_phone, stops[0], a, 1, "PARTIAL"), stamp=NEXT + "T00:20:00Z")
        S.resolve_conflicts_bulk(self.con, "APPLY", "가상 어제 실제 수거", request_id=steps["id"])
        _, result = self.upload(NEXT, second_phone, *(self.item(NEXT, second_phone, listed[0], a, n) for n in (1, 2)), *self.visit(NEXT, second_phone, listed[0], a, 3, "DONE"))
        self.assertEqual((result["conflict"], self.state(steps)), (0, ("DONE", 3, 0)))
        crew, phone = self.team("가상 저녁 팀")
        (evening, b), (restored, c) = (self.request() for _ in range(2))
        batch = self.plan(NEXT, crew, evening, restored)
        with patch("dgpc.assign.now", return_value=DAY + "T09:00:00Z"):
            _, payload, _ = phone.receive(S.make_bundle(self.con, batch["batch_id"])["frames"])
        begun = [self.item(DAY, phone, stop, line, 1, at="10:00") for stop, line in zip(payload["stops"], (b, c))]
        self.upload(NEXT, phone, *begun, stamp=DAY + "T10:05:00Z")
        _, result = self.upload(NEXT, phone, *self.visit(NEXT, phone, payload["stops"][0], b, 2, "PARTIAL"))
        self.assertEqual((result["conflict"], self.state(evening)[1]), (0, 2))
        spare = Phone(S.registration_text(self.con))
        self.link(crew, "가상 저녁 팀", S.register_device(self.con, spare.code(), "가상 새 휴대폰", confirm=True)["device_id"])
        spare.seq = phone.seq
        again = self.item(NEXT, spare, payload["stops"][1], c, 2, at="02:00", counted_from={"qty": 0, "seq": 0, "id": begun[1]["event_id"][:8]})
        going = self.visit(NEXT, spare, payload["stops"][1], c, 2, "PARTIAL", at="02:01", counted_from={"qty": 0, "seq": 0, "id": again["event_id"][:8]})
        _, result = self.upload(NEXT, spare, again, *going, stamp=NEXT + "T02:30:00Z")
        self.assertEqual((result["conflict"], self.state(restored)[1]), (0, 2), self.reasons(restored))

    def test_older_phone_app_count_below_the_earlier_pickup_is_reviewed(self):
        """세기 시작한 개수를 적지 않는 0.14.81 휴대폰: 앞 수거분보다 적은 누계만 확실히 가릴 수 있다."""
        first_phone, second_phone, [(r, line)], stops, listed, _ = self.two_teams()
        self.upload(DAY, first_phone, *self.visit(DAY, first_phone, stops[0], line, 1, "PARTIAL", old_app=True), stamp=NEXT + "T00:20:00Z")
        S.resolve_conflicts_bulk(self.con, "APPLY", "가상 어제 실제 수거", request_id=r["id"])
        _, result = self.upload(NEXT, second_phone, *self.visit(NEXT, second_phone, listed[0], line, 0, "NOT_COLLECTED", old_app=True))
        self.assertEqual((result["conflict"], self.state(r)), (2, ("ASSIGNED", 1, 2)))

    def test_finished_receipt_takes_only_a_pickup_that_is_really_missing(self):
        """완료된 접수의 [수거 처리]는 빠진 수거분이 있을 때만 열린다. 같은 수거를 두 번 넣게 안내하지 않는다."""
        first_phone, second_phone, lines, stops, listed, _ = self.two_teams(3)
        (typed, a), (whole, b), (short, c) = lines
        shown = lambda r: bool(S.get_request(self.con, r["id"])["collection"].get("missing"))
        self.enter(typed, a, 3, NEXT, NEXT + "T00:30:00Z")
        self.upload(NEXT, second_phone, *self.visit(NEXT, second_phone, listed[0], a, 3, "DONE"), *self.visit(NEXT, second_phone, listed[1], b, 3, "DONE"),
                    *self.visit(NEXT, second_phone, listed[2], c, 2, "DONE", confirmed=2))
        self.upload(DAY, first_phone, *(x for stop, (_, line) in zip(stops[1:], lines[1:]) for x in self.visit(DAY, first_phone, stop, line, 1, "PARTIAL")), stamp=NEXT + "T05:00:00Z")
        self.assertEqual([len(self.reasons(r)) for r in (typed, whole, short)], [2, 2, 2])
        self.assertEqual([shown(r) for r in (typed, whole, short)], [False, False, True], "PC에서 완료한 것·이미 3개를 채운 것은 빠진 것이 없다")
        for r, line in ((typed, a), (whole, b)):
            with self.assertRaisesRegex(C.UserError, "이미 모두 수거"):
                self.enter(r, line, 1, DAY, confirmed_qty=4)
        self.enter(short, c, 1, DAY, confirmed_qty=3)
        self.assertFalse(shown(short), "입력한 뒤에는 아직 거부하지 않았어도 다시 열리지 않는다")

    def test_pickup_typed_on_the_pc_is_not_shrunk_without_asking(self):
        """PC에 입력한 수거분도 휴대폰 수량을 [모두 반영]해 말없이 줄이거나 지우지 않는다."""
        first_phone, second_phone, lines, stops, listed, _ = self.two_teams(4)
        (rest, a), (none, b), (today, c), (before, d) = lines
        for r, line in ((rest, a), (none, b)):
            self.enter(r, line, 1, DAY, NEXT + "T00:30:00Z")
        self.enter(today, c, 2, NEXT, NEXT + "T02:00:00Z")
        self.upload(DAY, first_phone, *self.visit(DAY, first_phone, stops[2], c, 1, "PARTIAL"), *self.visit(DAY, first_phone, stops[3], d, 1, "PARTIAL"), stamp=NEXT + "T03:00:00Z")
        self.enter(before, d, 2, NEXT, NEXT + "T04:00:00Z")  # 기다리는 앞 팀 1개를 보지 못하고 오늘 수거분만 입력
        self.upload(NEXT, second_phone, *self.visit(NEXT, second_phone, listed[0], a, 2, "DONE", confirmed=2, old_app=True),
                    *self.visit(NEXT, second_phone, listed[1], b, 0, "NOT_COLLECTED"), stamp=NEXT + "T05:00:00Z")
        self.assertIn("거부", self.reasons(rest)[0])
        self.assertIn("PC 수거 처리", self.reasons(rest)[0])
        voided = self.con.execute("SELECT COUNT(*) FROM numbered_label WHERE status='VOID'").fetchone()[0]
        for r, kept in ((rest, 1), (none, 1), (today, 2), (before, 2)):
            got = S.resolve_conflicts_bulk(self.con, "APPLY", "가상 확인", request_id=r["id"])
            self.assertEqual(([f["kind"] for f in got["failed"]], self.state(r)[1]), (["ITEM_RESULT", "ATTEMPT"], kept), got)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM numbered_label WHERE status='VOID'").fetchone()[0], voided)
        for r, line, day in ((rest, a, NEXT), (today, c, DAY), (before, d, DAY)):  # 안내대로 하면 셋 다 3개
            self.enter(r, line, 2 if r is rest else 1, day)
            S.resolve_conflicts_bulk(self.con, "REJECT", "가상 PC에 입력함", request_id=r["id"])
            self.assertEqual(self.state(r), ("DONE", 3, 0))

    def test_visit_in_progress_is_not_overwritten_by_following_the_guide(self):
        """오늘 팀이 방문 도중 수량만 보낸 접수에 앞 팀 기록이 오면, 오늘 결과를 받은 뒤 처리하도록 알린다."""
        first_phone, second_phone, [(r, line)], stops, listed, _ = self.two_teams()
        self.upload(NEXT, second_phone, self.item(NEXT, second_phone, listed[0], line, 2, 2), stamp=NEXT + "T00:45:00Z")
        late = self.visit(DAY, first_phone, stops[0], line, 1, "PARTIAL")
        self.upload(DAY, first_phone, *late, stamp=NEXT + "T01:00:00Z")
        with self.assertRaisesRegex(C.UserError, "방문을 마친 결과를 받은 뒤"):
            S.resolve_conflict(self.con, late[0]["event_id"], "APPLY", "가상 확인")
        self.assertEqual(S.get_request(self.con, r["id"])["collection"]["unfinished"], 2, "입력창이 저장하면 사라질 수량을 알린다")
        self.enter(r, line, 1, DAY, NEXT + "T01:30:00Z")  # 그래도 먼저 입력했으면
        done = self.event(NEXT, second_phone, listed[0], body={"outcome": "DONE", "labels_checked": True, "labels_from": {line: 0}}, at="02:00")
        self.assertEqual(self.upload(NEXT, second_phone, done, stamp=NEXT + "T05:00:00Z")[1]["conflict"], 1)
        with self.assertRaisesRegex(C.UserError, "남은 품목"):
            S.resolve_conflict(self.con, done["event_id"], "APPLY", "가상 확인")
        self.assertEqual(self.state(r)[1:], (1, 1), "오늘 팀이 현장에서 확인한 2개 가운데 1개로 남아 '완료'로 닫히지 않는다")

    def test_split_files_and_corrections_keep_the_earlier_pickup(self):
        """전량으로 적었다가 다른 파일로 줄인 수량, 다른 파일로 온 방문 결과, 접수보다 많이 센 수량도 앞 수거분을 지우지 않는다."""
        first_phone, second_phone, lines, stops, listed, _ = self.two_teams(3)
        (fixed, a), (split, b), (extra, c) = lines
        early = [self.visit(DAY, first_phone, stop, line, 1, "PARTIAL") for stop, (_, line) in zip(stops, lines)]
        self.upload(DAY, first_phone, *early[0], *early[2], stamp=NEXT + "T00:20:00Z")
        for r in (fixed, extra):
            S.resolve_conflicts_bulk(self.con, "APPLY", "가상 어제 실제 수거", request_id=r["id"])
        self.assertEqual(self.upload(NEXT, second_phone, *self.visit(NEXT, second_phone, listed[0], a, 3, "DONE"), *self.visit(NEXT, second_phone, listed[1], b, 2, "DONE", confirmed=2))[1]["conflict"], 0)
        _, result = self.upload(NEXT, second_phone, *self.visit(NEXT, second_phone, listed[0], a, 2, "DONE", confirmed=2, at="02:00"),
                                *self.visit(NEXT, second_phone, listed[2], c, 4, "DONE", confirmed=4, at="02:10"), stamp=NEXT + "T03:00:00Z")
        self.assertEqual((result["conflict"], self.state(fixed)[1], self.state(extra)[1]), (4, 3, 1))
        for part in early[1]:  # 앞 팀이 수량과 방문 결과를 다른 파일로 보냄
            self.upload(DAY, first_phone, part, stamp=NEXT + "T04:00:00Z")
        got = S.resolve_conflicts_bulk(self.con, "APPLY", "가상 확인", request_id=split["id"])
        self.assertEqual((len(got["failed"]), self.state(split)), (2, ("DONE", 2, 0)), got)

    def test_replace_question_shows_the_ledger_numbers(self):
        """확인창의 숫자는 지금 장부의 수량이다: 다음 팀이 3개로 끝냈다가 2개로 고치면 1개가 아니라 3개에서 2개로 바뀐다."""
        first_phone, second_phone, lines, stops, listed, _ = self.two_teams(2)
        (fixed, a), (same, b) = lines
        self.upload(DAY, first_phone, *(x for stop, (_, line) in zip(stops, lines) for x in self.visit(DAY, first_phone, stop, line, 1, "PARTIAL")), stamp=NEXT + "T00:20:00Z")
        for r, _ in lines:
            S.resolve_conflicts_bulk(self.con, "APPLY", "가상 어제 실제 수거", request_id=r["id"])
        self.upload(NEXT, second_phone, *self.visit(NEXT, second_phone, listed[0], a, 3, "DONE"))
        less, equal = self.visit(NEXT, second_phone, listed[0], a, 2, "PARTIAL", at="02:00"), self.visit(NEXT, second_phone, listed[1], b, 1, "PARTIAL", at="02:10")
        self.assertEqual(self.upload(NEXT, second_phone, *less, *equal, stamp=NEXT + "T03:00:00Z")[1]["conflict"], 4)
        for e, numbers, text in ((less[0], {"from": 3, "to": 2}, "3개가 2개로"), (equal[0], {"from": 1, "to": 1}, "1개 그대로")):
            with self.assertRaisesRegex(C.StaleError, text) as asked:
                S.resolve_conflict(self.con, e["event_id"], "APPLY", "가상 확인")
            self.assertEqual(asked.exception.info["replace"], numbers)
        self.assertIn("줄어드니", self.reasons(fixed)[0])
        S.resolve_conflicts_bulk(self.con, "REJECT", "가상 지금 수량이 맞음", request_id=fixed["id"])
        more = self.visit(NEXT, second_phone, listed[0], a, 4, "DONE", confirmed=4, at="03:00")  # 접수보다 하나 더 실었다고 고침
        self.assertEqual(self.upload(NEXT, second_phone, *more, stamp=NEXT + "T04:00:00Z")[1]["conflict"], 2)
        self.assertIn("더 실은 것이 맞으면 반영", self.reasons(fixed)[0], "늘어난 수량을 거부하라고 하지 않는다")
        with self.assertRaisesRegex(C.StaleError, "3개가 4개로 바뀝니다. 더 실은 것이 맞으면"):
            S.resolve_conflict(self.con, more[0]["event_id"], "APPLY", "가상 확인")
        for e in more:  # 수량에 이어 방문 결과까지 반영하면 장부에 들어간다
            S.resolve_conflict(self.con, e["event_id"], "APPLY", "가상 확인", replace=True)
        self.assertEqual(self.state(fixed), ("DONE", 4, 0))

    def test_two_missing_items_are_entered_together(self):
        """완료된 접수에 두 품목이 빠졌으면 함께 넣게 한다: 하나만 넣으면 나머지를 넣을 길이 없어진다."""
        self.receive_collection_stock()
        first, first_phone = self.team("가상 앞 팀")
        second, second_phone = self.team("가상 다음 팀")
        r = S.create_request(self.con, {"name": "가상비공개주민", "phone": "01000009987", "address": "가상비공개주소", "dong": "충장동",
                                        "items": [{"fee_rate_id": self.fee, "qty": 3}, {"fee_rate_id": self.fee, "qty": 3}]})
        a, b = (line["line_id"] for line in S.get_request(self.con, r["id"])["collection"]["lines"])
        _, stops, _ = self.send(DAY, self.plan(DAY, first, r), first_phone)
        S.close_day(self.con, DAY)
        _, listed, _ = self.send(NEXT, self.plan(NEXT, second, r), second_phone)
        both = lambda day, phone, stop, got, outcome, sure: [self.item(day, phone, stop, a, got, sure), self.item(day, phone, stop, b, got, sure),
                                                            self.event(day, phone, stop, body={"outcome": outcome, "labels_checked": True, "labels_from": {a: 0, b: 0}})]
        self.upload(NEXT, second_phone, *both(NEXT, second_phone, listed[0], 2, "DONE", 2))
        self.upload(DAY, first_phone, *both(DAY, first_phone, stops[0], 1, "PARTIAL", 3), stamp=NEXT + "T05:00:00Z")
        now = S.get_request(self.con, r["id"])
        self.assertEqual((now["status"], now["collection"]["missing"]), ("DONE", True))
        body = lambda one, two: {"req_ver": now["req_ver"], "basis": now["collection"]["basis"], "labels_checked": True, "collected_on": DAY, "reason": "가상 앞 팀 수거분",
                                 "client_req_id": str(uuid.uuid4()), "items": [{"line_id": a, "qty": one, "confirmed_qty": 2 + one}, {"line_id": b, "qty": two, "confirmed_qty": 2 + two}]}
        with self.assertRaisesRegex(C.UserError, "함께 입력"):
            save_pc_collection(self.con, r["id"], body(1, 0))
        save_pc_collection(self.con, r["id"], body(1, 1))
        self.assertEqual(self.state(r), ("DONE", 6, 0))

    def test_entry_form_tells_when_the_visit_is_already_in_the_conflict_box(self):
        """두 품목 가운데 하나만 충돌하면 방문 결과도 충돌함에 있다: 더 올 결과가 없으니 반영된 수량까지 함께 입력하게 한다."""
        first_phone, second_phone, [(r, line)], stops, listed, _ = self.two_teams()
        self.upload(NEXT, second_phone, self.item(NEXT, second_phone, listed[0], line, 2, 2), stamp=NEXT + "T00:45:00Z")
        view = lambda: S.get_request(self.con, r["id"])["collection"]
        self.assertEqual((view()["unfinished"], view().get("visit_waiting")), (2, None))
        other = self.item(NEXT, second_phone, listed[0], "00000000-0000-4000-8000-00000000dead", 1)  # 접수에 없는 품목이라 충돌
        self.upload(NEXT, second_phone, other, self.event(NEXT, second_phone, listed[0]), stamp=NEXT + "T01:00:00Z")
        self.assertEqual((view()["unfinished"], view()["visit_waiting"]), (2, True))
        S.resolve_conflicts_bulk(self.con, "REJECT", "가상 먼저 거부", request_id=r["id"])
        self.assertEqual((view()["unfinished"], view().get("visit_waiting")), (2, True), "먼저 거부해도 더 올 결과가 없는 것은 같다")

    def test_applying_an_earlier_record_after_todays_count(self):
        """오늘 팀 수량을 먼저 반영한 접수의 어제 기록: 반영해도 더해지지 않는 수량은 막고 할 일을 알리며, 오늘 배정은 풀지 않는다."""
        self.receive_collection_stock()
        first, first_phone = self.team("가상 앞 팀")
        second, second_phone = self.team("가상 다음 팀")
        (part, a), (none, b) = (self.request() for _ in range(2))
        _, stops, _ = self.send(DAY, self.plan(DAY, first, part, none), first_phone)
        S.close_day(self.con, DAY)
        _, listed, _ = self.send(NEXT, self.plan(NEXT, second, part, none), second_phone)
        late = [*self.visit(DAY, first_phone, stops[0], a, 1, "PARTIAL"), *self.visit(DAY, first_phone, stops[1], b, 0, "NOT_COLLECTED")]
        self.upload(DAY, first_phone, *late, stamp=NEXT + "T00:20:00Z")
        counts = [self.item(NEXT, second_phone, stop, line, 2, 2) for stop, line in zip(listed, (a, b))]
        self.assertEqual(self.upload(NEXT, second_phone, *counts)[1]["conflict"], 1, "앞 수거분이 기다리는 접수만")
        S.resolve_conflict(self.con, counts[0]["event_id"], "APPLY", "가상 오늘 수량 먼저")
        with self.assertRaisesRegex(C.UserError, "방문을 마친 결과를 받은 뒤"):
            S.resolve_conflict(self.con, late[0]["event_id"], "APPLY", "가상 어제 실제 수거")
        with self.assertRaisesRegex(C.UserError, "품목 수량"):
            S.resolve_conflict(self.con, late[1]["event_id"], "APPLY", "가상 어제 실제 수거")
        self.assertEqual(S.resolve_conflicts_bulk(self.con, "APPLY", "가상 확인", request_id=none["id"])["failed"], [])
        for r in (part, none):
            now = S.get_request(self.con, r["id"])  # 아직 마치지 않은 오늘 방문의 수량은 장부 수량으로 본다(previous_total은 마친 방문만)
            self.assertEqual((now["status"], now["state"]["lines"][0]["qty_collected"]), ("IN_PROGRESS", 2))
            self.assertIsNotNone(C.one(self.con, "SELECT batch_id FROM active_assignment WHERE request_id=?", (r["id"],)))

    def test_pc_entry_for_an_earlier_day_keeps_todays_assignment(self):
        """어제 실제로 일부만 수거한 것을 오늘 PC에 입력해도 오늘 배정은 남고, 목록을 다시 보내라고 알린다. 다 수거했으면 푼다."""
        self.receive_collection_stock()
        crew, phone = self.team("가상 입력 팀")
        (part, a), (full, b), (today, c) = (self.request() for _ in range(3))
        batch = self.plan(NEXT, crew, part, full, today)
        self.send(NEXT, batch, phone)

        def enter(r, line, qty, day):
            now = S.get_request(self.con, r["id"])
            return save_pc_collection(self.con, r["id"], {"req_ver": now["req_ver"], "basis": now["collection"]["basis"], "labels_checked": True, "collected_on": day,
                                      "items": [{"line_id": line, "qty": qty}], "reason": "가상 실제 수거", "client_req_id": str(uuid.uuid4())})
        def active(r):
            return bool(C.one(self.con, "SELECT 1 AS x FROM active_assignment WHERE request_id=?", (r["id"],)))
        self.assertTrue(enter(part, a, 1, DAY)["assignment_kept"])
        self.assertNotIn("assignment_kept", enter(full, b, 3, DAY))
        self.assertNotIn("assignment_kept", enter(today, c, 1, NEXT))
        self.assertEqual((self.state(part), active(part)), (("ASSIGNED", 1, 2), True))
        self.assertEqual(C.one(self.con, "SELECT completed_at FROM request WHERE id=?", (part["id"],))["completed_at"], DAY + "T03:00:00Z")
        self.assertEqual((self.state(full), active(full)), (("DONE", 3, 0), False))
        self.assertEqual((self.state(today), active(today)), (("PARTIAL", 1, 2), False))
        self.assertTrue(next(b for b in S.list_batches(self.con, NEXT, for_send=True) if b["id"] == batch["batch_id"])["resend_needed"])

    def test_reclose_days_reads_only_the_marked_history(self):
        """첫 화면과 메뉴 배지마다 도는 질의라 변경 이력 전체를 읽지 않는다."""
        seen = []
        self.con.set_trace_callback(seen.append)
        try:
            close.reclose_days(self.con, DAY, NEXT)
        finally:
            self.con.set_trace_callback(None)
        sql = next(q for q in seen if "DISTINCT a.after_close" in q)
        plan = " / ".join(r["detail"] for r in C.rows(self.con, "EXPLAIN QUERY PLAN " + sql))
        self.assertIn("ix_audit_after_close", plan)

    def test_own_teams_late_results_are_still_applied(self):
        """막으면 안 되는 경우: 같은 팀의 정정, 뒤바뀐 파일, 되돌아온 팀, 이월 뒤의 어제 결과."""
        self.receive_collection_stock()
        crew, phone = self.team("가상 우리 팀")
        other, other_phone = self.team("가상 잠깐 맡은 팀")
        (fix, a), (swap, b), (back, c), (carried, d), (again, e) = (self.request() for _ in range(5))
        _, stops, _ = self.send(DAY, self.plan(DAY, crew, fix, swap, back, carried, again), phone)
        at = {s["request_id"]: s for s in stops}
        # 끝낸 뒤 같은 휴대폰이 고쳐 보냄
        self.upload(DAY, phone, *self.visit(DAY, phone, at[fix["id"]], a, 3, "DONE"))
        self.assertEqual(self.upload(DAY, phone, *self.visit(DAY, phone, at[fix["id"]], a, 0, "NOT_COLLECTED", at="00:50"))[1]["conflict"], 0)
        self.assertEqual(self.state(fix), ("NOT_COLLECTED", 0, 3))
        # 같은 휴대폰의 앞 파일이 나중에 옴: 반영하되 뒤 기록이 이김
        first = self.visit(DAY, phone, at[swap["id"]], b, 0, "NOT_COLLECTED", at="00:20")
        self.upload(DAY, phone, *self.visit(DAY, phone, at[swap["id"]], b, 3, "DONE"))
        self.assertEqual((self.upload(DAY, phone, *first)[1]["applied"], self.state(swap)), (2, ("DONE", 3, 0)))
        # 다른 팀으로 옮겼다가 돌아온 접수
        before = self.visit(DAY, phone, at[back["id"]], c, 1, "PARTIAL", at="00:20")
        S.edit_assignment(self.con, DAY, "move", {"request_id": back["id"], "to_crew_id": other})
        batch = next(x for x in S.current_assignment(self.con, DAY) if x["crew_id"] == other)
        _, lent, _ = self.send(DAY, batch, other_phone, at="00:25")
        S.edit_assignment(self.con, DAY, "move", {"request_id": back["id"], "to_crew_id": crew})
        self.assertEqual(self.upload(DAY, phone, *before)[1]["applied"], 2)
        self.assertEqual(self.upload(DAY, phone, *self.visit(DAY, phone, at[back["id"]], c, 3, "DONE", at="00:55"))[1]["applied"], 2)
        self.assertEqual(self.upload(DAY, other_phone, *self.visit(DAY, other_phone, lent[0], c, 0, "NOT_COLLECTED"))[1]["conflict"], 2)
        self.assertEqual(self.state(back), ("DONE", 3, 0))
        # 마감 이월 뒤 도착한 어제 결과: 새 날짜에 배정했든 아니든 같은 팀이면 반영
        self.upload(DAY, phone, *self.visit(DAY, phone, at[again["id"]], e, 1, "PARTIAL"))
        yesterday = [*self.visit(DAY, phone, at[carried["id"]], d, 3, "DONE", at="07:00"), *self.visit(DAY, phone, at[again["id"]], e, 3, "DONE", at="07:10")]
        S.close_day(self.con, DAY)
        self.plan(NEXT, crew, carried)
        self.assertEqual(self.upload(NEXT, phone, *yesterday)[1]["applied"], 4)
        self.assertEqual((self.state(carried), self.state(again)), (("DONE", 3, 0), ("DONE", 3, 0)))

    def test_replaced_phone_of_the_same_team_and_an_older_record(self):
        """교체·복원한 휴대폰의 남은 기록은 반영한다. 이미 반영된 결과보다 먼저 적은 다른 휴대폰·앞 세대 기록은 담당자가 본다."""
        self.receive_collection_stock()
        name = "가상 교체 팀"
        crew, before = self.team(name)
        old_dev = str(uuid.UUID(bytes=before.id))
        (rest, a), (older, b), (restored, c), (unclear, d) = (self.request() for _ in range(4))
        _, stops, _ = self.send(DAY, self.plan(DAY, crew, rest, older, restored, unclear), before)
        self.upload(DAY, before, *self.visit(DAY, before, stops[0], a, 1, "PARTIAL", at="00:30"))
        waiting = self.visit(DAY, before, stops[1], b, 0, "NOT_COLLECTED", at="00:31")
        after = Phone(S.registration_text(self.con))
        new_dev = S.register_device(self.con, after.code(), "가상 새 단말", confirm=True)["device_id"]
        self.link(crew, name, new_dev)
        _, result = self.upload(DAY, after, *self.visit(DAY, after, stops[0], a, 3, "DONE"), *self.visit(DAY, after, stops[1], b, 3, "DONE"),
                                *self.visit(DAY, after, stops[3], d, 3, "DONE"))
        self.assertEqual((result["applied"], result["conflict"]), (6, 0), "앞 휴대폰이 낸 결과를 같은 팀의 새 휴대폰이 이어서 끝냄")
        self.link(crew, name, old_dev)
        unsure = self.visit(DAY, before, stops[3], d, 0, "NOT_COLLECTED")
        for e in unsure:
            e["device_ts"] = "2099-01-01T00:00:00Z"
        _, result = self.upload(DAY, before, *waiting, *unsure, stamp=DAY + "T02:00:00Z")
        self.assertEqual((result["applied"], result["conflict"]), (0, 4))
        self.assertEqual((self.state(rest), self.state(older), self.state(unclear)), (("DONE", 3, 0),) * 3)
        self.assertTrue(all("다른 휴대폰" in x for x in self.reasons(older)), self.reasons(older))
        # 같은 휴대폰이라도 백업 복원 앞 세대의 이른 기록은 순번으로 앞뒤를 가릴 수 없다
        lost = self.visit(DAY, before, stops[2], c, 0, "NOT_COLLECTED", at="00:32")
        kept = self.visit(DAY, before, stops[2], c, 3, "DONE", at="00:45")
        for e in lost:
            e["gen"] = "0000000a"
        for e in kept:
            e["gen"] = "0000000b"
        self.assertEqual(self.upload(DAY, before, *kept)[1]["applied"], 2)
        self.assertEqual((self.upload(DAY, before, *lost)[1]["conflict"], self.state(restored)), (2, ("DONE", 3, 0)))

    def test_old_list_cannot_finish_a_request_whose_items_changed(self):
        """접수 품목을 바꾼 뒤 옛 목록의 '완료'가 와도, 하나도 싣지 않은 새 품목이 수거 완료가 되지 않는다."""
        self.receive_collection_stock()
        crew, phone = self.team("가상 품목 변경 팀")
        (swapped, a), (added, b), (fewer, c), (split, d) = (self.request(qty=1) for _ in range(4))
        _, stops, _ = self.send(DAY, self.plan(DAY, crew, swapped, added, fewer, split), phone)

        def edit(r, items):
            now = S.get_request(self.con, r["id"])
            S.update_request(self.con, r["id"], {**{k: now[k] for k in ("name", "phone", "address", "dong", "planned_date", "req_ver")}, "items": items}, "가상 품목 변경")
        new = {"fee_rate_id": self.fee, "qty": 1}
        for r, line in ((swapped, a), (split, d)):
            edit(r, [new])
        edit(added, [{**new, "line_id": b}, new])
        with C.tx(self.con):  # 두 품목 중 하나만 뺀 접수
            edit(fewer, [{**new, "line_id": c}, new])
        gone = next(i["line_id"] for i in S.get_request(self.con, fewer["id"])["items"] if i["line_id"] != c)
        edit(fewer, [{**new, "line_id": c}])
        lost = self.item(DAY, phone, stops[2], gone, 1, 1)
        done = [self.visit(DAY, phone, stop, line, 1, "DONE", confirmed=1) for stop, line in zip(stops, (a, b, c, d))]
        _, result = self.upload(DAY, phone, *done[0], *done[1], lost, *done[2], done[3][0])
        self.assertEqual((result["applied"], result["conflict"]), (2, 6))
        self.assertEqual(self.upload(DAY, phone, done[3][1])[1]["conflict"], 1, "방문 결과가 다른 파일로 나뉘어 와도 같다")
        self.assertEqual([self.state(r)[0::2] for r in (swapped, added, fewer, split)], [("ASSIGNED", 1), ("IN_PROGRESS", 1), ("IN_PROGRESS", 0), ("ASSIGNED", 1)])
        # 거부하지 않고 같은 옛 목록에서 다시 저장해도 완료가 되지 않는다
        again = self.event(DAY, phone, stops[0], at="00:50")
        self.assertEqual(self.upload(DAY, phone, again)[1]["conflict"], 1)
        for events, r in ((done[0], swapped), (done[1], added)):
            with self.assertRaisesRegex(C.UserError, "남은 품목"):
                S.resolve_conflict(self.con, events[1]["event_id"], "APPLY", "가상 확인")
            self.assertEqual(self.state(r)[2], 1)
        bulk = S.resolve_conflicts_bulk(self.con, "APPLY", "가상 확인", request_id=swapped["id"])
        self.assertEqual((bulk["resolved"], len(bulk["failed"])), (0, 3))
        S.resolve_conflicts_bulk(self.con, "REJECT", "가상 확인", request_id=swapped["id"])
        self.assertEqual(self.state(swapped)[0::2], ("ASSIGNED", 1), "거부한 뒤에도 새 품목은 수거할 일로 남음")
        # 남은 품목이 없는 접수는 담당자가 완료로 반영할 수 있다
        bulk = S.resolve_conflicts_bulk(self.con, "APPLY", "가상 확인", request_id=fewer["id"])
        self.assertEqual((bulk["resolved"], len(bulk["failed"]), self.state(fewer)), (1, 1, ("DONE", 1, 0)))
        # 새 목록을 받은 뒤의 결과는 그대로 반영
        _, fresh, _ = self.send(DAY, self.plan(DAY, crew, swapped, added, split, at="01:00"), phone, at="01:05")
        line = next(i["line_id"] for i in S.get_request(self.con, swapped["id"])["items"])
        stop = next(s for s in fresh if s["request_id"] == swapped["id"])
        self.assertEqual(self.upload(DAY, phone, *self.visit(DAY, phone, stop, line, 1, "DONE", at="01:10", confirmed=1), stamp=DAY + "T01:20:00Z")[1]["applied"], 2)
        self.assertEqual(self.state(swapped), ("DONE", 1, 0))

    def test_late_result_of_an_earlier_day_keeps_todays_assignment(self):
        """어제 배정의 늦은 일부·미수거 결과는 어제 실적으로만 남고, 오늘 다시 배정한 접수를 배정·목록에서 빼지 않는다."""
        self.receive_collection_stock()
        crew, phone = self.team("가상 이틀 팀")
        (ontime, a), (part, b), (missed, c), (full, d), (today, e), (mixed, f) = (self.request() for _ in range(6))
        everyone = (ontime, part, missed, full, today, mixed)
        _, stops, _ = self.send(DAY, self.plan(DAY, crew, *everyone), phone)
        first = self.visit(DAY, phone, stops[0], a, 1, "PARTIAL")
        late = [*self.visit(DAY, phone, stops[1], b, 1, "PARTIAL"), *self.visit(DAY, phone, stops[2], c, 0, "NOT_COLLECTED"), *self.visit(DAY, phone, stops[3], d, 3, "DONE")]
        carried = self.visit(DAY, phone, stops[5], f, 1, "PARTIAL")
        self.upload(DAY, phone, *first)  # 비교 기준: 결과를 제때 넣고 다시 배정한 접수
        S.close_day(self.con, DAY)
        batch = self.plan(NEXT, crew, *everyone)
        _, listed, _ = self.send(NEXT, batch, phone)
        self.assertEqual((stops[1]["assign_ver"], listed[1]["assign_ver"]), (1, 1), "갱신본 번호만으로는 어느 날 결과인지 모른다")
        _, result = self.upload(DAY, phone, *late, stamp=NEXT + "T00:30:00Z")
        self.assertEqual((result["applied"], result["conflict"], result["labels_assigned"]), (6, 0, 4))

        def kept(r):
            row = C.one(self.con, "SELECT status, planned_date, completed_at FROM request WHERE id=?", (r["id"],))
            active = C.one(self.con, "SELECT batch_id FROM active_assignment WHERE request_id=?", (r["id"],))
            got = {}
            for s in read_traces(self.con, [r])[r["id"]]["segments"]:
                got[s["date"]] = got.get(s["date"], 0) + s["qty"]
            return (*row.values(), active and active["batch_id"], got)
        self.assertEqual(kept(ontime), ("ASSIGNED", NEXT, DAY + "T00:40:00Z", batch["batch_id"], {DAY: 1}))
        self.assertEqual(kept(part), kept(ontime), "늦게 넣어도 제때 넣은 것과 같다")
        self.assertEqual(kept(missed), ("ASSIGNED", NEXT, DAY + "T00:40:00Z", batch["batch_id"], {}))
        self.assertEqual(kept(full), ("DONE", NEXT, DAY + "T00:40:00Z", None, {DAY: 3}), "남은 것이 없으면 배정을 푼다")
        self.assertEqual((self.team_row(crew)["applied"], self.team_row(crew, NEXT)["applied"]), (4, 0), "어제 배정의 결과로 센다")
        dong = C.one(self.con, "SELECT id FROM dong WHERE name='충장동'")["id"]

        def book():  # 실제 수거일 기준 일일 대장(어제·오늘)과 월보
            return [official_forms.daily_data(self.con, dong, day)["totals"]["qty"] for day in (DAY, NEXT)] + [official_forms.monthly_data(self.con, dong, DAY[:7])["totals"]["qty"]]
        self.assertEqual(book(), [5, 0, 5], "늦게 넣은 어제 수거분도 어제 대장과 월보에 그대로 잡힌다")
        # 앞 기록까지 다시 담긴 오늘 날짜의 파일: 기기 시각으로 어제 결과임을 가린다. 오늘 결과는 지금처럼 배정을 푼다
        self.assertEqual(self.upload(NEXT, phone, *carried, *self.visit(NEXT, phone, listed[4], e, 1, "PARTIAL"))[1]["conflict"], 0)
        self.assertEqual((kept(mixed)[0], kept(mixed)[3], kept(today)[0], kept(today)[3]), ("ASSIGNED", batch["batch_id"], "PARTIAL", None))
        # 한 건을 더한 새 갱신본에도 남은 품목으로 실린다
        extra, _ = self.request()
        S.edit_assignment(self.con, NEXT, "insert", {"request_id": extra["id"], "crew_id": crew})
        current = next(x for x in S.current_assignment(self.con, NEXT) if x["crew_id"] == crew)
        _, again, _ = self.send(NEXT, current, phone, at="01:30")
        items = {s["request_id"]: [i["qty"] - i["prior_collected"] for i in s["items"]] for s in again}
        self.assertEqual((items[part["id"]], items[missed["id"]]), ([2], [3]))
        # 오늘 마저 수거하면 어제 1개, 오늘 2개로 나뉜다
        stop = next(s for s in again if s["request_id"] == part["id"])
        self.upload(NEXT, phone, *self.visit(NEXT, phone, stop, b, 3, "DONE", at="01:40"), stamp=NEXT + "T02:00:00Z")
        self.assertEqual(kept(part), ("DONE", NEXT, NEXT + "T01:40:00Z", None, {DAY: 1, NEXT: 2}))
        self.assertEqual(book(), [6, 3, 9])

    def test_final_results_that_still_release_the_assignment(self):
        """지난 날의 결과가 아니면 지금처럼 배정을 푼다: 같은 날 앞 갱신본, 어제 목록으로 오늘 방문, 현장 접수(갱신본 0).
        다른 팀에 다시 배정된 접수의 어제 결과를 충돌함에서 반영하면 바로 반영한 것과 같이 오늘 배정을 남긴다."""
        crew, phone = self.team("가상 갱신본 팀")
        other, _ = self.team("가상 넘겨받은 팀")
        (same, a), (moved, b), (field, c), (visited, d) = (self.request() for _ in range(4))
        with C.tx(self.con):
            self.con.execute("UPDATE request SET origin_device=(SELECT device_id FROM crew WHERE id=?) WHERE id=?", (crew, field["id"]))
        _, stops, _ = self.send(DAY, self.plan(DAY, crew, same, moved, visited), phone)
        self.send(DAY, self.plan(DAY, crew, same, moved, visited, at="00:20"), phone, at="00:25")
        self.upload(DAY, phone, *self.visit(DAY, phone, stops[0], a, 1, "PARTIAL", at="00:22"))
        for r in (moved, visited):
            S.edit_assignment(self.con, DAY, "remove", {"request_id": r["id"]})
        S.confirm_plan(self.con, NEXT, {other: [{"request_id": moved["id"]}], crew: [{"request_id": field["id"]}, {"request_id": visited["id"]}]})
        self.assertEqual(self.upload(DAY, phone, *self.visit(NEXT, phone, stops[2], d, 1, "PARTIAL"), stamp=NEXT + "T01:00:00Z")[1]["applied"], 2)
        late = self.visit(DAY, phone, stops[1], b, 1, "PARTIAL", at="00:23")
        self.assertEqual(self.upload(DAY, phone, *late, stamp=NEXT + "T00:30:00Z")[1]["conflict"], 2)
        S.resolve_conflicts_bulk(self.con, "APPLY", "가상 확인", request_id=moved["id"])
        own = {"request_id": field["id"], "assign_ver": 0, "req_ver": field["req_ver"]}
        self.assertEqual(self.upload(DAY, phone, *self.visit(DAY, phone, own, c, 1, "PARTIAL"), stamp=NEXT + "T00:31:00Z")[1]["applied"], 2)
        for r in (same, field, visited):
            self.assertEqual(self.state(r), ("PARTIAL", 1, 2))
            self.assertIsNone(C.one(self.con, "SELECT batch_id FROM active_assignment WHERE request_id=?", (r["id"],)))
        self.assertEqual(self.state(moved), ("ASSIGNED", 1, 2))
        self.assertEqual(C.one(self.con, """SELECT b.crew_id FROM active_assignment a JOIN assignment_batch b ON b.id=a.batch_id
            WHERE a.request_id=?""", (moved["id"],))["crew_id"], other)

    def test_old_list_cannot_finish_a_request_whose_quantity_grew(self):
        """목록을 보낸 뒤 같은 품목의 수량을 늘린 접수: 옛 수량만 확인한 '완료'는 충돌함으로, 늘어난 수량까지 확인했으면 반영한다."""
        self.receive_collection_stock()
        crew, phone = self.team("가상 수량 변경 팀")
        (grown, a), (counted, b), (reduced, c) = (self.request(qty=n) for n in (1, 1, 3))
        _, stops, _ = self.send(DAY, self.plan(DAY, crew, grown, counted, reduced), phone)
        for r, line, qty in ((grown, a, 2), (counted, b, 2), (reduced, c, 1)):
            now = S.get_request(self.con, r["id"])
            S.update_request(self.con, r["id"], {**{k: now[k] for k in ("name", "phone", "address", "dong", "planned_date", "req_ver")},
                                                 "items": [{"fee_rate_id": self.fee, "qty": qty, "line_id": line}]}, "가상 수량 변경")
        old = self.visit(DAY, phone, stops[0], a, 1, "DONE", confirmed=1)
        _, result = self.upload(DAY, phone, *old, *self.visit(DAY, phone, stops[1], b, 2, "DONE", confirmed=2), *self.visit(DAY, phone, stops[2], c, 3, "DONE"))
        self.assertEqual((result["applied"], result["conflict"]), (5, 1))
        self.assertEqual((self.state(counted), self.state(reduced)), (("DONE", 2, 0), ("DONE", 3, 0)), "줄인 접수는 현장에서 확인한 수량 그대로")
        self.assertEqual((self.state(grown)[0], self.reasons(grown)), ("IN_PROGRESS", ["휴대폰은 완료로 적었으나 지금 접수에 남은 품목이 있음(1개) — PC 수거 처리에 현장 확인 수량과 실제 수거분을 먼저 입력한 뒤 거부하세요"]))
        with self.assertRaisesRegex(C.UserError, "남은 품목이 1개"):
            S.resolve_conflict(self.con, old[1]["event_id"], "APPLY", "가상 확인")
        # PC 수거 처리에 확인 수량 2, 실제 수거 1을 입력하면 남은 1개가 다음 수거로 남는다
        now = S.get_request(self.con, grown["id"])
        save_pc_collection(self.con, grown["id"], {"req_ver": now["req_ver"], "basis": now["collection"]["basis"], "labels_checked": True, "collected_on": DAY,
                           "items": [{"line_id": a, "confirmed_qty": 2, "qty": 1}], "reason": "가상 1개 남음", "client_req_id": str(uuid.uuid4())})
        with self.assertRaises(C.UserError):
            S.resolve_conflict(self.con, old[1]["event_id"], "APPLY", "가상 확인")
        S.resolve_conflict(self.con, old[1]["event_id"], "REJECT", "가상 수량 확인")
        self.assertEqual(self.state(grown), ("PARTIAL", 1, 1))

    def test_visit_result_waits_while_its_items_are_in_conflict(self):
        """끝내지 않은 방문의 품목 결과가 충돌함에 있는데 방문 결과만 반영되지 않게 한다."""
        self.receive_collection_stock()
        crew, phone = self.team("가상 나눠 보낸 팀")
        other, _ = self.team("가상 옮겨 간 팀")
        r, line = self.request()
        _, stops, _ = self.send(DAY, self.plan(DAY, crew, r), phone)
        item, final = self.visit(DAY, phone, stops[0], line, 3, "DONE")
        S.edit_assignment(self.con, DAY, "move", {"request_id": r["id"], "to_crew_id": other})
        self.assertEqual(self.upload(DAY, phone, item)[1]["conflict"], 1)
        S.edit_assignment(self.con, DAY, "move", {"request_id": r["id"], "to_crew_id": crew})
        self.assertEqual(self.upload(DAY, phone, item, final)[1]["conflict"], 1)
        self.assertEqual(self.state(r)[0::2], ("ASSIGNED", 3))
        with self.assertRaisesRegex(C.UserError, "품목 결과"):
            S.resolve_conflict(self.con, final["event_id"], "APPLY", "가상 확인")
        self.assertEqual(S.resolve_conflicts_bulk(self.con, "APPLY", "가상 확인", request_id=r["id"]), {"resolved": 2, "failed": [], "closed_dates": []})
        self.assertEqual(self.state(r), ("DONE", 3, 0))

    def test_hold_after_everything_was_collected_goes_to_review(self):
        """다 수거한 접수에 온 보류·미수거: 수량을 함께 고친 정정만 반영하고, 남은 것이 없으면 담당자가 본다."""
        self.receive_collection_stock()
        crew, phone = self.team("가상 보류 팀")
        (held, a), (fixed, b), (zero, c) = (self.request() for _ in range(3))
        _, stops, _ = self.send(DAY, self.plan(DAY, crew, held, fixed, zero), phone)
        self.upload(DAY, phone, *(e for stop, line in zip(stops, (a, b, c)) for e in self.visit(DAY, phone, stop, line, 3, "DONE")))
        # 같은 날 다시 받은 목록: 끝난 접수가 남은 품목 없이 실린다
        batch = S.current_assignment(self.con, DAY)[0]
        _, again, _ = self.send(DAY, batch, phone, at="01:30")
        stop = next(s for s in again if s["request_id"] == held["id"])
        self.assertEqual((stop["revisit"], stop["items"]), (True, []))
        _, result = self.upload(DAY, phone, self.event(DAY, phone, stop, body={"outcome": "ON_HOLD"}, at="01:40"),
                                self.event(DAY, phone, stop, "REVISIT_APPT", {"date": NEXT}, at="01:41"), stamp=DAY + "T02:00:00Z")
        self.assertEqual((result["applied"], result["conflict"]), (0, 2))
        self.assertEqual((self.state(held), S.get_request(self.con, held["id"])["planned_date"]), (("DONE", 3, 0), DAY))
        self.assertTrue(all("이미 모두 수거" in x for x in self.reasons(held)), self.reasons(held))
        S.resolve_conflicts_bulk(self.con, "REJECT", "가상 이미 수거함", request_id=held["id"])
        self.assertEqual(self.state(held), ("DONE", 3, 0))
        # 수량까지 고친 정정(다 실었다고 적었으나 못 실음 / 현장에 물건이 없었음)
        _, result = self.upload(DAY, phone, *self.visit(DAY, phone, stops[1], b, 0, "ON_HOLD", at="01:42"),
                                *self.visit(DAY, phone, stops[2], c, 0, "NOT_COLLECTED", at="01:43", confirmed=0), stamp=DAY + "T02:10:00Z")
        self.assertEqual((result["applied"], result["conflict"]), (4, 0))
        self.assertEqual((self.state(fixed), self.state(zero)), (("ON_HOLD", 0, 3), ("NOT_COLLECTED", 0, 0)))

    def test_unload_of_a_disconnected_phone_is_reviewed_not_dropped(self):
        """팀 연결이 풀린 휴대폰의 하차 기록: 충돌함에서 보고, 어느 팀 것인지 이력으로 확실할 때만 반영한다."""
        first, phone = self.team("가상 하차 1팀")
        second, _ = self.team("가상 하차 2팀")
        dev = str(uuid.UUID(bytes=phone.id))
        self.send(DAY, self.plan(DAY, first, self.request()[0]), phone)

        def unload(version, **body):
            e = self.event(DAY, phone, {"request_id": "", "assign_ver": version, "req_ver": None}, "UNLOAD", {"place": "가상 반입지", "at_time": "11:40", **body})
            e["assign_ver"] = version
            return e
        self.link(first, "가상 하차 1팀", None)
        only = unload(0, volume_m3=1.5)
        empty = unload(1, volume_m3=0, work_date=DAY)
        _, result = self.upload(DAY, phone, only, empty)
        self.assertEqual((result["conflict"], result["ignored"], result.get("unloads", 0)), (1, 1, 0))
        self.assertEqual(S.list_unloads(self.con, DAY), [])
        shown, = S.list_conflicts(self.con)
        self.assertEqual((shown["kind"], shown["unload_crew"]), ("UNLOAD", "가상 하차 1팀"))
        S.resolve_conflict(self.con, only["event_id"], "APPLY", "가상 확인")
        saved, = S.list_unloads(self.con, DAY)
        self.assertEqual((saved["crew_id"], saved["volume_m3"], saved["at_time"]), (first, 1.5, "11:40"))
        # 두 팀에 연결됐던 휴대폰: 그날 그 갱신본을 보낸 팀이 분명한 기록만 반영
        self.link(second, "가상 하차 2팀", dev)
        self.link(second, "가상 하차 2팀", None)
        listed, unknown, rejected = unload(1, weight_kg=300, work_date=DAY), unload(0, volume_m3=2, work_date=NEXT), unload(1, volume_m3=9, work_date=DAY)
        self.assertEqual(self.upload(DAY, phone, listed, unknown, rejected)[1]["conflict"], 3)
        self.assertEqual({c["event_id"]: c["unload_crew"] for c in S.list_conflicts(self.con)},
                         {listed["event_id"]: "가상 하차 1팀", unknown["event_id"]: None, rejected["event_id"]: "가상 하차 1팀"})
        S.resolve_conflict(self.con, listed["event_id"], "APPLY", "가상 확인")
        with self.assertRaisesRegex(C.UserError, "일일 마감.*직접 입력"):
            S.resolve_conflict(self.con, unknown["event_id"], "APPLY", "가상 확인")
        S.resolve_conflict(self.con, unknown["event_id"], "REJECT", "가상 직접 입력")
        S.resolve_conflict(self.con, rejected["event_id"], "REJECT", "가상 중복")
        self.assertEqual([(u["crew_id"], u["weight_kg"]) for u in S.list_unloads(self.con, DAY) if u["weight_kg"]], [(first, 300)])
        self.assertEqual((len(S.list_unloads(self.con, DAY)), S.list_unloads(self.con, NEXT), S.list_conflicts(self.con)), (2, [], []))

    def test_late_unloads_are_edits_after_the_close_by_every_route(self):
        """마감한 날에 하차를 PC에 넣거나, 휴대폰 결과로 받거나, 충돌함에서 반영하면 '마감 후 수정'과 '다시 마감할 날'에 나온다."""
        crew, phone = self.team("가상 하차팀")
        dev = str(uuid.UUID(bytes=phone.id))

        def unload(**body):
            return self.event(DAY, phone, {"request_id": "", "assign_ver": 1, "req_ver": None}, "UNLOAD",
                              {"place": "가상 반입지", "at_time": "11:40", "work_date": DAY, **body})
        def edits():
            return [(e["entity"], e["request_id"], e["receipt_no"], e["reason"]) for e in S.day_summary(self.con, DAY)["post_close_edits"]]
        def late(text):
            self.assertEqual((edits()[-1], close.reclose_days(self.con, DAY, NEXT)), (("unload", None, "", text), [DAY]))
            S.close_day(self.con, DAY)
            self.assertEqual(close.reclose_days(self.con, DAY, NEXT), [])
        add = lambda **body: S.add_unload(self.con, {"crew_id": crew, "work_date": DAY, "place": "가상 반입지", **body})
        add(volume_m3=1)
        self.upload(DAY, phone, unload(volume_m3=2))
        S.close_day(self.con, DAY)
        self.assertEqual((edits(), close.reclose_days(self.con, DAY, NEXT)), ([], []))  # 마감 전 하차는 마감에 들어 있다
        add(volume_m3=3.2, weight_kg=450)
        late("가상 하차팀 · 3.2m³ · 450kg")
        event = unload(weight_kg=1200)
        data, result = self.upload(DAY, phone, event)
        self.assertEqual((result["unloads"], result["closed_dates"]), (1, [DAY]))
        late("가상 하차팀 · 1,200kg")
        self.upload(DAY, phone, event)  # 같은 기록이 다시 와도 한 번만
        self.assertEqual((len(edits()), close.reclose_days(self.con, DAY, NEXT)), (2, []))
        # 팀 연결이 풀린 휴대폰 → 충돌함 → 반영
        self.link(crew, "가상 하차팀", None)
        event = unload(volume_m3=5)
        self.assertEqual(self.upload(DAY, phone, event)[1]["conflict"], 1)
        self.assertEqual((len(edits()), close.reclose_days(self.con, DAY, NEXT)), (2, []))
        self.link(crew, "가상 하차팀", dev)
        self.assertEqual(S.resolve_conflict(self.con, event["event_id"], "APPLY", "가상 확인"), [DAY])
        late("가상 하차팀 · 5m³")
        # 단독 방식 휴대폰의 백업
        solo = {"state": {"mode": "SOLO", "requests": [], "events": [unload(volume_m3=6)]}}
        self.assertEqual(S.import_solo(self.con, b"solo", "", crew, opened=solo)["closed_dates"], [DAY])
        late("가상 하차팀 · 6m³")
        add(volume_m3=1, work_date=NEXT)
        self.assertEqual(close.reclose_days(self.con, DAY, NEXT), [])

    def test_recent_import_keeps_the_team_the_phone_had_then(self):
        crew, phone = self.team("가상 지난 연결 팀")
        _, stops, _ = self.send(DAY, self.plan(DAY, crew, self.request()[0]), phone)
        _, linked = self.upload(DAY, phone, self.event(DAY, phone, stops[0], "ARRIVE", {}))
        S.import_photos(self.con, phone.seal({"schema": "dg.photos/1", "photos": []}, S.TYPE_PHOTOS))
        self.link(crew, "가상 지난 연결 팀", None)
        _, unlinked = self.upload(DAY, phone, self.event(DAY, phone, stops[0], "ARRIVE", {}), stamp=DAY + "T02:00:00Z")
        code, recent = self.get("imports/recent", self.admin_cookie)
        self.assertEqual(code, 200)
        self.assertEqual({x["id"]: x["crew"] for x in recent if x["kind"] == "RESULT"}, {linked["import_id"]: "가상 지난 연결 팀", unlinked["import_id"]: None})
        self.assertEqual([x["crew"] for x in recent if x["kind"] == "PHOTO"], ["가상 지난 연결 팀"])

    def test_display_must_precede_import_and_include_the_stop(self):
        crew, phone = self.team("가상 발송 제외 팀")
        a, _ = self.request()
        b, _ = self.request()
        batch = self.plan(DAY, crew, a, b)
        S.reschedule_requests(self.con, [b["id"]], NEXT, "OTHER", "가상 출발 전 일정 변경")
        not_yet_sent, _ = S.build_daylist(self.con, batch["batch_id"])
        first = self.event(DAY, phone, not_yet_sent["stops"][0], at="01:00")
        self.assertEqual(self.upload(DAY, phone, first)[1]["applied"], 1)
        _, stops, _ = self.send(DAY, batch, phone, at="01:00")
        self.assertEqual([s["request_id"] for s in stops], [a["id"]])
        old_stop = {"request_id": b["id"], "assign_ver": batch["assign_ver"], "req_ver": b["req_ver"]}
        _, result = self.upload(DAY, phone, self.event(DAY, phone, old_stop, at="01:10"), stamp=DAY + "T01:20:00Z")
        self.assertEqual(result["applied"], 1)
        row = self.team_row(crew)
        self.assertEqual((row["total"], row["applied"], row["missing"]), (1, 0, 1))


if __name__ == "__main__":
    unittest.main()
