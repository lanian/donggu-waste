"""두 임시 SQLCipher 업무 DB로 날짜별 공유 마감의 수신·재시도·확정 경계를 검사한다."""
import datetime as dt
import json
import os
from pathlib import Path
import socket
import tempfile
import threading
import unittest
from unittest.mock import patch

import test_peer_sync as fixture
from dgpc import (area, close, close_receipt_store, core, finance, intake, ops, payments, peer_close, peer_records, peer_sync, peer_transport,
                  privacy, reports, service, store)


A, B = "가상A동", "가상B동"
DAY = core.today_kst()
OLD = (dt.date.fromisoformat(DAY) - dt.timedelta(days=90)).isoformat()


class PeerCloseTests(unittest.TestCase):
    pair = fixture.PeerSyncTest.pair

    def setUp(self):
        fixture.PeerSyncTest.setUp(self)
        self.pair()
        self.hq, self.dong = self.a[0], self.b[0]
        self.node = self.b[2]["node_id"]
        self.assertTrue(self.hq.execute("PRAGMA cipher_version").fetchone()[0])

    def request(self, con, dong=A, day=DAY):
        return service.create_request(con, {
            "name": "가상 마감 신청", "phone": "01000000000", "address": "가상 시험로 12", "dong": dong,
            "planned_date": day, "items": [{"name": "가상 시험품", "qty": 1}],
        })["id"]

    def view(self, day=DAY):
        return close.day_summary(self.hq, day)["peer"]

    def receive(self, manifest=None, complete=True, scope="*"):
        if manifest is None:
            manifest = peer_close.outbound(self.dong, scope, want=peer_close.wanted(self.hq, self.node))
        result = peer_close.ingest(self.hq, self.node, manifest, complete=complete, scope=scope)
        self.hq.execute("UPDATE peer_partner SET state=?,last_ok=? WHERE node_id=?",
                        ("OK" if complete else "SYNCING", core.now(), self.node))
        return result

    def test_disconnect_keeps_numbers_but_blocks_until_reconnected(self):
        self.request(self.dong)
        self.b[1].listen()
        self.a[1].sync_one(self.node)
        self.assertEqual(self.view()["combined"]["open"], 1)
        self.b[1].close()
        with self.assertRaises(core.UserError):
            self.a[1].sync_one(self.node)
        self.assertEqual(self.view()["sources"][0]["figures"]["open"], 1)
        with self.assertRaisesRegex(core.UserError, "연결"):
            close.close_day(self.hq, DAY)
        close.close_day(self.dong, DAY)
        self.receive()
        self.assertEqual(close.close_day(self.hq, DAY)["seq"], 1)

    def test_office_that_closed_before_it_went_off_does_not_hold_the_headquarters(self):
        """동이 마감했고 본청이 그 최종 숫자를 받았으면, 그 뒤 동 PC를 꺼도 본청 마감과 팀장 확인에 사유가 필요 없다."""
        self.request(self.dong)
        close.close_day(self.dong, DAY)
        self.b[1].listen()
        self.a[1].sync_one(self.node)
        self.b[1].close()
        with self.assertRaises(core.UserError):
            self.a[1].sync_one(self.node)
        view = self.view()
        source, = view["sources"]
        self.assertEqual((source["status"], source["away"], source["blocking"], source["figures"]["carried"]), ("CLOSED", True, False, 1))
        self.assertIn("연결되지 않음", source["reason"])
        self.assertEqual((view["blockers"], view["unchecked"], view["pending"], view["combined"]["carried"]), ([], [], [], 1))
        self.assertNotIn("unchecked", close.close_day(self.hq, DAY))
        actor = core.ACTOR.set("가상팀장")
        self.addCleanup(core.ACTOR.reset, actor)
        self.assertEqual(close.approve_close(self.hq, DAY)["status"], "APPROVED")
        sent = next(d for d in peer_close.outbound(self.hq, A, want=[])["days"] if d["work_date"] == DAY)
        self.assertTrue(sent["confirmed"], "확인하고 마감한 회차이므로 동에 확정으로 알린다")
        # 같은 숫자로 돌아오면 할 일이 없고, 꺼진 사이 달라졌으면 다시 마감할 날이다.
        self.receive()
        self.assertEqual((self.view()["sources"][0]["away"], close.reclose_days(self.hq, OLD, DAY)), (False, []))
        self.request(self.dong)
        self.receive()
        self.assertEqual(close.reclose_days(self.hq, OLD, DAY), [DAY])
        with self.assertRaisesRegex(core.UserError, "다시 마감"):
            close.close_day(self.hq, DAY)

    def test_offline_office_without_its_final_figures_still_needs_a_reason(self):
        """마감 전, 마감 뒤 수정, 다 받지 못한 자료, 연결은 되는데 반영하지 못한 상대는 꺼진 PC의 마감으로 치지 않는다."""
        def held(text="사유를 적고"):
            self.assertEqual([(s["status"], s["away"]) for s in self.view()["sources"]], [("WAITING", False)])
            with self.assertRaisesRegex(core.UserError, text):
                close.close_day(self.hq, DAY)
        self.request(self.dong)
        self.receive()
        self.lose()
        held()  # 마감 전
        close.close_day(self.dong, DAY)
        self.request(self.dong)
        self.receive()
        self.lose()
        held()  # 마감 뒤 수정
        close.close_day(self.dong, DAY)
        self.receive()
        self.lose()
        self.assertTrue(self.view()["sources"][0]["away"])
        with core.tx(self.hq):  # 상대의 더 새 목록을 알고 있는데 이 날짜는 예전 것
            self.hq.execute("UPDATE peer_close_source SET source_seq=source_seq+1")
        held()
        self.receive()
        self.receive(complete=False)  # 새 목록을 받다가 끊김
        self.lose()
        held()
        self.receive()
        for message in ("", "연결은 됐지만 자료를 반영하지 못함"):
            self.lose()
            self.hq.execute("UPDATE peer_partner SET message=?", (message,))
            held("확정 보류")

    def test_office_that_is_on_but_unreachable_one_way_is_not_taken_as_gone(self):
        """본청에서만 연결이 안 되고 동 PC는 켜져 있으면(주소·방화벽), 마감 뒤에도 고칠 수 있으므로 사유 없이 넘어가지 않는다."""
        self.request(self.dong)
        close.close_day(self.dong, DAY)
        for side in (self.a, self.b):
            side[1].listen()
        self.a[1].sync_one(self.node)
        port = core.one(self.hq, "SELECT port FROM peer_partner")["port"]
        self.hq.execute("UPDATE peer_partner SET port=?", (fixture.free_port(),))
        fail = lambda: self.assertRaises(core.UserError, self.a[1].sync_one, self.node)
        shown = lambda: [(s["status"], s["away"]) for s in self.view()["sources"]]
        fail()
        self.assertEqual(shown(), [("CLOSED", True)])  # 아직은 꺼진 PC와 구별되지 않는다
        self.request(self.dong)
        self.b[1].sync_one(self.a[2]["node_id"])  # 동 → 본청은 된다
        for _ in range(2):
            self.assertEqual(shown(), [("WAITING", False)])
            self.assertIn("상대 PC는 켜져", peer_sync.status(self.hq)["peers"][0]["message"])
            with self.assertRaisesRegex(core.UserError, "연결"):
                close.close_day(self.hq, DAY)
            fail()  # 다시 걸어도 안 되는 것만으로 꺼진 PC가 되지 않는다
        # 전처럼 10분 뒤에는 사유를 적고 넘어갈 수 있다.
        aged = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=11)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.hq.execute("UPDATE peer_partner SET last_ok=?", (aged,))
        self.assertEqual(self.close_unchecked()["unchecked"]["reason"], "가상 동 PC 고장")
        # 주소를 고쳐 다시 연결되면 표시가 사라지고 바뀐 숫자가 온다.
        self.hq.execute("UPDATE peer_partner SET port=?", (port,))
        self.a[1].sync_one(self.node)
        self.assertEqual((peer_sync.status(self.hq)["peers"][0]["message"], close.reclose_days(self.hq, OLD, DAY)), ("", [DAY]))

    def closed_and_received(self):
        self.request(self.dong)
        close.close_day(self.dong, DAY)
        self.b[1].listen()
        self.a[1].sync_one(self.node)

    def fail_sync(self):
        with self.assertRaises(core.UserError):
            self.a[1].sync_one(self.node)

    def assert_reason_needed(self):
        """켜져 있던 것을 안 상대는 사유 없이 넘어가지 않고, 전처럼 10분 뒤에는 사유를 적고 넘어갈 수 있다."""
        self.assertEqual([(s["status"], s["away"]) for s in self.view()["sources"]], [("WAITING", False)])
        with self.assertRaisesRegex(core.UserError, "확정 보류"):
            close.close_day(self.hq, DAY)

    def assert_passed_with_reason_after_ten_minutes(self):
        aged = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=11)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.hq.execute("UPDATE peer_partner SET last_ok=?", (aged,))
        with self.assertRaisesRegex(core.UserError, "사유를 적고"):
            close.close_day(self.hq, DAY)
        self.assertEqual(self.close_unchecked()["unchecked"]["reason"], "가상 동 PC 고장")

    def test_office_that_accepts_the_connection_but_fails_to_authenticate_is_not_taken_as_gone(self):
        """접속은 되는데 인증을 마치지 못하면 꺼진 PC가 아니다. 그 뒤 꺼져도 다시 연결될 때까지 최종 숫자로 보지 않는다."""
        self.closed_and_received()
        port = core.one(self.hq, "SELECT port FROM peer_partner")["port"]
        with socket.create_server(("127.0.0.1", 0)) as other:
            def hang_up():
                with other.accept()[0]:
                    pass
            worker = threading.Thread(target=hang_up, daemon=True)
            worker.start()
            self.hq.execute("UPDATE peer_partner SET port=?", (other.getsockname()[1],))
            self.request(self.dong)  # 마감 뒤 고쳤지만 본청은 모른다
            self.fail_sync()
            worker.join(5)
        self.assert_reason_needed()
        self.assertIn("마치지 못했습니다", peer_sync.status(self.hq)["peers"][0]["message"])
        self.fail_sync()  # 이제 아무도 받지 않는다
        self.assert_reason_needed()
        self.assert_passed_with_reason_after_ten_minutes()
        self.hq.execute("UPDATE peer_partner SET port=?", (port,))
        self.a[1].sync_one(self.node)
        self.assertEqual(close.reclose_days(self.hq, OLD, DAY), [DAY])

    def test_office_that_drops_the_reply_is_not_taken_as_gone_until_it_answers_again(self):
        """인증까지 되고 응답이 끊긴 상대도 켜져 있다. 다시 온전히 받은 뒤 꺼지면 전처럼 사유 없이 마감한다."""
        self.closed_and_received()
        with patch.object(peer_close, "outbound", side_effect=RuntimeError("가상 응답 실패")):  # 동 PC만 부른다
            self.fail_sync()
        self.assert_reason_needed()
        self.a[1].sync_one(self.node)
        self.assertEqual(peer_sync.status(self.hq)["peers"][0]["message"], "")
        self.b[1].close()
        self.fail_sync()
        self.assertEqual([(s["status"], s["away"]) for s in self.view()["sources"]], [("CLOSED", True)])
        self.assertNotIn("unchecked", close.close_day(self.hq, DAY))

    def test_office_whose_newer_data_could_not_be_taken_is_not_taken_as_gone_when_it_goes_off(self):
        """새 자료를 반영하지 못했거나 프로그램 버전이 달랐던 상대가 꺼지면, 가진 숫자가 최종인지 알 수 없다."""
        self.closed_and_received()
        port = core.one(self.hq, "SELECT port FROM peer_partner")["port"]
        for error in (ValueError("가상 형식 오류"), peer_close.PeerVersionError("가상 버전")):
            with self.subTest(type(error).__name__):
                self.hq.execute("UPDATE peer_partner SET port=?", (port,))
                self.a[1].sync_one(self.node)
                with patch.object(peer_close, "ingest", side_effect=error):
                    self.fail_sync()
                self.assertEqual([s["away"] for s in self.view()["sources"]], [False])
                self.hq.execute("UPDATE peer_partner SET port=?", (fixture.free_port(),))
                for _ in range(2):
                    self.fail_sync()
                    self.assert_reason_needed()
        self.assert_passed_with_reason_after_ten_minutes()

    def drop_reply_then_go_off(self):
        """동이 마감 뒤 고쳤고, 본청은 응답이 끊긴 것까지만 안 채 동 PC가 꺼졌다."""
        self.closed_and_received()
        self.request(self.dong)
        with patch.object(peer_close, "outbound", side_effect=RuntimeError("가상 응답 실패")):
            self.fail_sync()
        self.b[1].close()
        self.fail_sync()
        self.assert_reason_needed()

    def assert_not_passed_before_the_next_attempt(self):
        """다시 연결해 보기 전에는 오래 연결되지 않은 상대라도 사유로 건너뛰지 못한다. 이미 켜져 있을 수 있다."""
        kept = core.one(self.hq, "SELECT last_ok FROM peer_partner")["last_ok"]
        aged = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=11)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.hq.execute("UPDATE peer_partner SET last_ok=?", (aged,))
        with self.assertRaisesRegex(core.UserError, "확정 보류"):
            self.close_unchecked()
        self.hq.execute("UPDATE peer_partner SET last_ok=?", (kept,))

    def test_restarting_the_headquarters_does_not_forget_that_the_office_was_on(self):
        self.drop_reply_then_go_off()
        for _ in range(2):  # 거푸 다시 켜도 같다
            with patch.object(peer_sync.threading, "Thread"):  # 시작 처리만 하고 자동 연결은 아래에서 직접 한다
                self.a[1].start()
            self.a[1]._thread = None
            self.assert_not_passed_before_the_next_attempt()
        self.fail_sync()
        self.assert_reason_needed()
        self.assert_passed_with_reason_after_ten_minutes()

    def test_approving_the_same_card_again_does_not_forget_that_the_office_was_on(self):
        self.drop_reply_then_go_off()
        peer_sync.approve(self.hq, {"card": self.b[2], "scope": A, "label": "가상 PC B"})
        self.assert_not_passed_before_the_next_attempt()
        self.fail_sync()
        self.assert_reason_needed()
        self.assert_passed_with_reason_after_ten_minutes()

    def test_office_that_calls_in_while_the_headquarters_waits_for_it_is_not_taken_as_gone(self):
        """방화벽이 막으면 본청은 시간 초과까지 기다린다. 그 사이 동 PC가 걸어 왔으면 켜져 있는 것이다."""
        self.closed_and_received()
        self.a[1].listen()
        self.request(self.dong)
        connect, office = peer_transport._connect, self.b[2]["port"]

        def blocked(raw, address, *rest):
            if address[1] != office:
                return connect(raw, address, *rest)
            self.b[1].sync_one(self.a[2]["node_id"])
            raise TimeoutError("가상 시간 초과")
        with patch.object(peer_transport, "_connect", blocked):
            self.fail_sync()
        self.assert_reason_needed()
        self.assertIn("상대 PC는 켜져", peer_sync.status(self.hq)["peers"][0]["message"])

    def test_failure_after_the_whole_list_arrived_does_not_hold_the_close(self):
        """목록을 온전히 받은 뒤 확인증을 돌려주다 끊긴 것은 가진 숫자를 의심할 이유가 아니다. 계속 실패해도, 그 뒤 꺼져도 마감할 수 있다."""
        self.request(self.dong)
        close.close_day(self.dong, DAY)
        self.b[1].listen()
        with patch.object(close_receipt_store, "accept", side_effect=ValueError("가상 확인증 실패")):  # 동 PC만 부른다
            for _ in range(2):
                self.fail_sync()
                self.assertEqual([(s["status"], s["blocking"]) for s in self.view()["sources"]], [("CLOSED", False)])
        self.b[1].close()
        self.fail_sync()
        self.assertEqual([(s["status"], s["away"]) for s in self.view()["sources"]], [("CLOSED", True)])
        self.assertNotIn("unchecked", close.close_day(self.hq, DAY))

    def test_late_unloads_do_not_push_an_edited_old_day_out_of_the_shared_list(self):
        """35일보다 오래된 날은 최근 고친 20일만 보낸다. 집계에 없는 하차가 그 자리를 차지하면 안 된다."""
        back = lambda n: (dt.date.fromisoformat(DAY) - dt.timedelta(days=n)).isoformat()
        edited, others = back(80), [back(40 + i) for i in range(21)]
        for day in (edited, *others):
            close.close_day(self.dong, day)
        self.dong.execute("UPDATE day_close_log SET closed_at=?", ((dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=38)).strftime("%Y-%m-%dT%H:%M:%SZ"),))
        service.cancel_request(self.dong, self.request(self.dong, day=edited), "가상 취소")
        old = lambda: [(d["work_date"], d["state"]) for d in peer_close.outbound(self.dong, "*")["days"] if d["work_date"] < back(35)]
        self.assertEqual(old(), [(edited, "STALE")])
        crew = service.save_crew(self.dong, {"name": "가상 하차팀"})
        for day in others:
            service.add_unload(self.dong, {"crew_id": crew, "work_date": day, "place": "가상 반입지", "volume_m3": 1})
        self.assertEqual(old(), [(edited, "STALE")])

    def lose(self, minutes=11, node=None):
        """상대 PC가 꺼진 뒤 minutes분 동안 접속이 되지 않은 상태."""
        at = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.hq.execute("UPDATE peer_partner SET state='WAITING',message=?,last_ok=? WHERE node_id=?",
                        (peer_close.NO_ANSWER, at, node or self.node))

    def close_unchecked(self, reason="가상 동 PC 고장", nodes=None):
        return close.close_day(self.hq, DAY, unchecked_reason=reason, unchecked_nodes=[self.node] if nodes is None else nodes)

    def test_unreachable_office_is_closed_with_a_reason_and_closed_again_after_it_returns(self):
        remote, own = self.request(self.dong), self.request(self.hq, B)
        self.b[1].listen()
        self.a[1].sync_one(self.node)
        self.b[1].close()
        with self.assertRaises(core.UserError):
            self.a[1].sync_one(self.node)
        # 방금 끊긴 상대는 사유로 넘어가지 못한다. 켜져 있는 PC면 그동안 다시 연결된다.
        with self.assertRaisesRegex(core.UserError, "연결"):
            self.close_unchecked()
        aged = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=11)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.hq.execute("UPDATE peer_partner SET last_ok=?", (aged,))
        view = self.view()
        self.assertEqual([(u["label"], u["last_ok"], u["seq"]) for u in view["unchecked"]], [("가상 PC B", aged, 0)])
        with self.assertRaisesRegex(core.UserError, "사유를 적고"):
            close.close_day(self.hq, DAY)
        with self.assertRaisesRegex(core.UserError, "화면에 없던"):
            self.close_unchecked(nodes=[])
        done = self.close_unchecked()
        self.assertEqual((done["unchecked"]["reason"], [p["label"] for p in done["unchecked"]["peers"]]), ("가상 동 PC 고장", ["가상 PC B"]))
        # 본청 접수만 이월한다.
        self.assertEqual([c["id"] for c in done["carried"]], [own])
        self.assertEqual(core.one(self.dong, "SELECT planned_date FROM request WHERE id=?", (remote,))["planned_date"], DAY)
        # 사유 글은 '마감 후 수정 사유'처럼 이력 본문 밖에 두고 조회할 때 붙인다.
        self.assertNotIn("고장", self.hq.execute("SELECT detail FROM audit_log WHERE entity='day' AND action='CLOSE'").fetchone()[0])
        shown = json.loads(next(a for a in service.list_audit(self.hq, "day") if a["action"] == "CLOSE")["detail"])
        self.assertEqual((shown["reason"], shown["unchecked"]), ("가상 동 PC 고장", ["가상 PC B"]))
        self.assertIn("동 자료 미확인: 가상 PC B · 가상 동 PC 고장", reports.daily_report(self.hq, DAY)["unchecked_close"])
        # 팀장은 같은 표시를 보고 확인한다. 동 PC에는 확정으로 보내지 않는다.
        self.assertEqual(close.day_summary(self.hq, DAY)["closed"]["unchecked"], done["unchecked"])
        self.assertEqual(ops.S.one(self.hq, "SELECT status FROM day_close_log")["status"], "RECORDED")
        actor = core.ACTOR.set("가상팀장")
        self.addCleanup(core.ACTOR.reset, actor)
        close.approve_close(self.hq, DAY)
        sent = next(d for d in peer_close.outbound(self.hq, A, want=[])["days"] if d["work_date"] == DAY)
        self.assertEqual((sent["state"], sent["seq"], sent["confirmed"]), ("CLOSED", 1, False))
        self.assertEqual(close.reclose_days(self.hq, OLD, DAY), [])
        # 돌아온 동 PC의 자료가 오면 숫자가 같아도 다시 마감할 날이다.
        self.receive()
        self.assertEqual(close.reclose_days(self.hq, OLD, DAY), [DAY])
        with self.assertRaisesRegex(core.UserError, "원본 PC에서 마감"):
            self.close_unchecked()
        close.close_day(self.dong, DAY)
        self.receive()
        again = close.close_day(self.hq, DAY, unchecked_reason="남은 글", unchecked_nodes=[self.node])
        self.assertNotIn("unchecked", again)
        rounds = close.day_summary(self.hq, DAY)["closes"]
        self.assertEqual([(c["seq"], bool(c["unchecked"])) for c in rounds], [(1, True), (2, False)])
        self.assertEqual((close.reclose_days(self.hq, OLD, DAY), reports.daily_report(self.hq, DAY)["unchecked_close"]), ([], ""))

    def test_review_of_an_unchecked_round_waits_for_a_new_round_once_the_office_returns(self):
        self.request(self.dong)
        self.receive()
        self.lose()
        self.close_unchecked()
        actor = core.ACTOR.set("가상팀장")
        self.addCleanup(core.ACTOR.reset, actor)
        self.receive()  # 이미 받은 것과 같은 자료가 다시 왔다.
        self.assertEqual((self.view()["returned"], self.view()["changed"]), (["가상 PC B"], []))
        with self.assertRaisesRegex(core.UserError, "다시 연결"):
            close.approve_close(self.hq, DAY)
        self.lose(0)
        with self.assertRaisesRegex(core.UserError, "다시 연결"):
            close.approve_close(self.hq, DAY)
        close.close_day(self.dong, DAY)
        self.receive()
        close.close_day(self.hq, DAY)
        # 정상으로 마감한 회차라도 확인 전에 동이 마감을 고친 채 꺼지면 담당자의 사유 없이 넘어가지 않는다.
        self.request(self.dong)
        self.receive()
        self.lose()
        core.ACTOR.set("가상다른팀장")
        with self.assertRaisesRegex(core.UserError, "담당자가 사유를 적고"):
            close.approve_close(self.hq, DAY)

    def test_a_reason_never_passes_an_office_that_can_be_checked(self):
        self.request(self.dong)
        self.receive()
        set_state = lambda state, message="": self.hq.execute("UPDATE peer_partner SET state=?,message=?", (state, message))
        self.lose()
        self.assertEqual(len(self.view()["unchecked"]), 1)
        for state, message in (("OK", ""), ("SYNCING", ""), ("UPDATE_REQUIRED", ""), ("REVOKED", ""), ("WAITING", ""),
                               ("WAITING", "연결은 됐지만 자료를 반영하지 못함")):
            with self.subTest(state=state, message=message):
                set_state(state, message)
                self.assertEqual(self.view()["unchecked"], [])
                with self.assertRaisesRegex(core.UserError, "확정 보류"):
                    self.close_unchecked()
        # 같은 원본을 쓰는 PC가 둘이면 꺼져 있어도 원본부터 가린다.
        self.lose()
        self.hq.execute("""INSERT INTO peer_partner(node_id,cert_pem,issuer,label,host,port,scope,grant_epoch,last_ok,state,message)
            SELECT ?,cert_pem,'fixture-copy','가상 복구 PC',host,port,scope,grant_epoch,last_ok,state,message FROM peer_partner""", ("e"*64,))
        peer_close.ingest(self.hq, "e"*64, peer_close.outbound(self.dong, "*"), complete=True, scope="*")
        with self.assertRaisesRegex(core.UserError, "같은 원본"):
            self.close_unchecked(nodes=[self.node, "e"*64])
        self.assertEqual(self.hq.execute("SELECT COUNT(*) FROM day_close_log").fetchone()[0], 0)

    def test_program_start_forgets_yesterdays_failed_connection(self):
        self.lose()
        self.assertEqual(len(self.view()["unchecked"]), 1)
        with patch.object(self.a[1], "_loop"):
            self.a[1].start()
        self.assertEqual((self.view()["unchecked"], len(self.view()["blockers"])), ([], 1))

    def test_unchecked_close_reason_is_erased_with_old_close_notes(self):
        self.lose()
        self.close_unchecked("가상 주민 이름")
        tomorrow = (dt.date.fromisoformat(DAY) + dt.timedelta(days=1)).isoformat()
        with core.tx(self.hq):
            privacy._purge_old_notes(self.hq, tomorrow)
        kept = close.day_summary(self.hq, DAY)["closed"]["unchecked"]
        self.assertEqual((kept["reason"], kept["peers"][0]["label"]), (privacy.PURGED, "가상 PC B"))

    def test_originals_outside_the_office_scope_are_listed_and_reach_headquarters_only_with_full_share(self):
        self.request(self.dong)
        moved, unset = self.request(self.dong, B), self.request(self.dong, "")
        day = close.day_summary(self.dong, DAY)
        self.assertEqual((day["total"], {(x["id"], x["dong"] or "", x["status"]) for x in day["outside_scope"]}),
                         (1, {(moved, B, "RECEIVED"), (unset, "", "RECEIVED")}))
        self.assertTrue(all(x["receipt_no"] for x in day["outside_scope"]))
        self.assertEqual(close.day_summary(self.dong, DAY, crew_id="")["outside_scope"], [])
        # 한 동만 공유하면 본청은 벗어난 두 건을 모르고, 전체 동을 공유하면 세고 무엇을 해야 하는지도 알린다.
        self.receive(peer_close.outbound(self.dong, A), scope=A)
        self.assertEqual((self.view()["combined"]["total"], len(self.view()["blockers"])), (1, 1))
        self.receive()
        view = self.view()
        self.assertEqual(view["combined"]["total"], 3)
        reasons = " ".join(b["reason"] for b in view["blockers"])
        self.assertIn(f"{B} 마감 전", reasons)
        self.assertIn("담당 동을 지정하세요", reasons)
        self.assertEqual(close.day_summary(self.hq, DAY)["outside_scope"], [])
        self.assertEqual(close.close_day(self.dong, DAY)["outside_scope"], 2)
        saved = json.loads(self.dong.execute("SELECT summary_json FROM day_close_log").fetchone()[0])
        self.assertEqual(saved["outside_scope"], 2)

    def test_elapsed_day_alone_does_not_block_confirmed_reception(self):
        self.receive()
        two_days = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.hq.execute("UPDATE peer_close_source SET checked_at=?", (two_days,))
        self.assertEqual(self.view()["blockers"], [])
        self.assertEqual(self.view()["sources"][0]["checked_at"], two_days)

    def test_update_required_after_success_retains_figures_and_holds_both_actions(self):
        self.request(self.dong)
        close.close_day(self.dong, DAY)
        self.receive()
        close.close_day(self.hq, DAY)
        before = self.view()["sources"][0]
        self.hq.execute("UPDATE peer_partner SET state='UPDATE_REQUIRED' WHERE node_id=?", (self.node,))
        after = self.view()["sources"][0]
        self.assertEqual(after["status"], "UPDATE_REQUIRED")
        self.assertEqual((after["checked_at"], after["figures"]), (before["checked_at"], before["figures"]))
        actor = core.ACTOR.set("가상검토자")
        self.addCleanup(core.ACTOR.reset, actor)
        for action in (close.close_day, close.approve_close):
            with self.assertRaisesRegex(core.UserError, "버전"):
                action(self.hq, DAY)

    def test_partial_transfer_cannot_confirm_or_refresh_last_complete_day(self):
        self.receive()
        self.request(self.dong)
        close.close_day(self.dong, DAY)
        current = peer_close.outbound(self.dong, "*")
        self.receive(current, complete=False)
        with self.assertRaisesRegex(core.UserError, "수신"):
            close.close_day(self.hq, DAY)
        self.receive(current)
        self.receive(current)
        self.assertEqual((self.view()["combined"]["carried"], self.view()["blockers"]), (1, []))

    def test_scope_shrink_removes_all_prior_dates_including_same_second(self):
        peer_sync.configure(self.dong, dict(enabled=True, scope="*", label="가상 다른 본청",
                            host="127.0.0.1", port=self.b[2]["port"]))
        self.request(self.dong, A)
        self.request(self.dong, B)
        self.request(self.dong, B, OLD)
        with patch.object(peer_close, "now", return_value=core.now()):
            wide = peer_close.outbound(self.dong, "*", want=[OLD])
            self.receive(wide)
            narrow = peer_close.outbound(self.dong, A)
            self.receive(narrow, scope=A)
        source = self.view()["sources"][0]
        self.assertEqual((source["group"], source["figures"]["total"]), (A, 1))
        self.assertIsNone(self.view(OLD)["sources"][0]["figures"])
        with self.assertRaises(peer_close.PeerDataError):
            self.receive(wide, scope=A)
        peer_sync.remove(self.hq, self.node)
        self.assertEqual(self.view()["sources"], [])

    def test_selected_historical_day_is_fetched_and_rechecked_separately(self):
        self.request(self.dong, day=OLD)
        stamp = core.now()
        with patch.object(peer_close, "now", return_value=stamp):
            self.receive()
            self.assertEqual(self.view(OLD)["sources"][0]["status"], "MISSING")
            self.assertIn(OLD, peer_close.wanted(self.hq, self.node))
            self.receive()
        old = self.view(OLD)["sources"][0]
        self.assertEqual((old["status"], old["figures"]["total"], old["checked_at"]), ("OPEN", 1, stamp))
        # 이전에 업무 없음으로 받았던 과거 날짜에도 뒤늦게 접수할 수 있다.
        empty = (dt.date.fromisoformat(OLD) - dt.timedelta(days=1)).isoformat()
        self.view(empty)
        self.receive()
        self.assertEqual(self.view(empty)["sources"][0]["status"], "NONE")
        self.request(self.dong, day=empty)
        self.receive(peer_close.outbound(self.dong, "*"))
        self.assertTrue(self.view(empty)["blockers"])
        self.assertIn(empty, peer_close.wanted(self.hq, self.node))
        self.receive()
        self.assertEqual(self.view(empty)["sources"][0]["status"], "OPEN")

    def test_late_snapshot_cannot_replace_a_post_close_edit_or_approve_old_round(self):
        close.close_day(self.dong, DAY)
        before = peer_close.outbound(self.dong, "*")
        self.receive(before)
        close.close_day(self.hq, DAY)
        self.request(self.dong)
        self.receive()
        self.assertEqual(self.view()["sources"][0]["status"], "STALE")
        self.receive(before)
        self.assertEqual(self.view()["sources"][0]["status"], "STALE")
        close.close_day(self.dong, DAY)
        self.receive()
        actor = core.ACTOR.set("가상검토자")
        self.addCleanup(core.ACTOR.reset, actor)
        with self.assertRaisesRegex(core.UserError, "다시 기록"):
            close.approve_close(self.hq, DAY)
        self.assertEqual(close.close_day(self.hq, DAY)["seq"], 2)

    def test_source_rechecks_prepared_close_before_transport_release(self):
        manifest = peer_close.outbound(self.dong, "*")
        self.assertTrue(peer_close.can_release(self.dong, manifest))
        self.request(self.dong)
        self.assertFalse(peer_close.can_release(self.dong, manifest))

    def test_same_lineage_on_two_approved_nodes_holds_without_summing(self):
        self.request(self.dong)
        close.close_day(self.dong, DAY)
        manifest = peer_close.outbound(self.dong, "*")
        self.receive(manifest)
        self.hq.execute("""INSERT INTO peer_partner(node_id,cert_pem,issuer,label,host,port,scope,grant_epoch,last_ok,state)
            SELECT ?,cert_pem,'fixture-copy','가상 복구 PC',host,port,scope,grant_epoch,last_ok,state FROM peer_partner""", ("e"*64,))
        peer_close.ingest(self.hq, "e"*64, manifest, complete=True, scope="*")
        self.assertIsNone(self.view()["combined"])
        with self.assertRaisesRegex(core.UserError, "같은 원본"):
            close.close_day(self.hq, DAY)

    def test_shared_copy_of_local_lineage_is_not_added_to_this_pc(self):
        self.request(self.hq)
        self.receive(peer_close.outbound(self.hq, "*"))
        self.assertIsNone(self.view()["combined"])
        with self.assertRaisesRegex(core.UserError, "같은 원본"):
            close.close_day(self.hq, DAY)

    def test_duplicate_request_in_two_origins_withholds_unresolvable_sum(self):
        self.request(self.hq)
        batch = peer_records.export_changes(self.hq, self.node, "*", 0)
        peer_records.apply_changes(self.hq, self.node, "*", batch)
        self.receive()
        view = self.view()
        self.assertEqual(view["duplicates"], 1)
        self.assertIsNone(view["combined"])
        with self.assertRaisesRegex(core.UserError, "중복"):
            close.close_day(self.hq, DAY)

    def test_cancelled_only_work_is_not_reported_as_empty(self):
        rid = self.request(self.dong)
        service.cancel_request(self.dong, rid, "가상 취소")
        self.receive()
        src = self.view()["sources"][0]
        self.assertEqual((src["status"], src["figures"]["cancelled"]), ("OPEN", 1))
        self.assertNotIn(rid, json.dumps(peer_close.outbound(self.dong, "*")))

    def transfer(self):
        rate = next(f for f in service.FEE_ROWS.values() if f["price"] == 15000 and f["status"] == "CONFIRMED")
        rid = service.create_request(self.dong, {"name": "가상 이관", "phone": "01000000000", "address": "가상로",
            "dong": A, "planned_date": DAY, "items": [{"fee_rate_id": rate["id"], "qty": 1}]})["id"]
        crew = service.save_crew(self.dong, {"name": "가상 이관팀"})
        service.confirm_plan(self.dong, DAY, {crew: [{"request_id": rid}]})
        service.set_requests_dong(self.dong, [rid], B, "가상 담당 이관")
        return rid

    def test_origin_close_does_not_carry_or_release_another_dongs_assignment(self):
        rid = self.transfer()
        original = core.one(self.dong, "SELECT batch_id FROM active_assignment WHERE request_id=?", (rid,))
        self.assertIsNotNone(original)
        summary = close.day_summary(self.dong, DAY)
        self.assertEqual((summary["total"], summary["carry"], summary["no_result"]), (0, [], []))
        self.assertEqual(close.close_day(self.dong, DAY)["carried"], [])
        self.assertEqual(core.one(self.dong, "SELECT planned_date FROM request WHERE id=?", (rid,))["planned_date"], DAY)
        self.assertEqual(core.one(self.dong, "SELECT batch_id FROM active_assignment WHERE request_id=?", (rid,)), original)

    def test_transferred_origin_requires_responsible_dongs_matching_close_and_not_origin_close(self):
        rid = self.transfer()
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="dg-close-b-"))
        with patch.dict(os.environ, DG_STATE=str(Path(tmp) / "state"), DG_DB_KEY="synthetic-peer-close-b"):
            b = store.connect(create=True)
        self.addCleanup(b.close)
        for name in (A, B):
            area.save_dong(b, {"name": name})
        card = peer_sync.configure(b, {"enabled": True, "scope": B, "label": B, "host": "127.0.0.1", "port": fixture.free_port()})["card"]
        peer_sync.approve(b, {"card": self.b[2], "scope": A})
        peer_sync.approve(self.hq, {"card": card, "scope": B})
        def pull_b():
            peer_close.ingest(self.hq, card["node_id"], peer_close.outbound(b, "*"), scope="*", complete=True)
            self.hq.execute("UPDATE peer_partner SET state='OK',last_ok=? WHERE node_id=?", (core.now(), card["node_id"]))
        def accept_at_b():
            peer_close.ingest(b, self.node, peer_close.outbound(self.dong, B), scope=B, complete=True)
            b.execute("UPDATE peer_partner SET state='OK',last_ok=?", (core.now(),))
        self.receive()
        pull_b()
        view = self.view()
        self.assertEqual((view["combined"]["total"], view["combined"]["levied"]), (1, 15000))
        self.assertEqual(view["by_dong"][B]["levied"], 15000)
        # 이관받은 동의 PC가 꺼졌을 때만 그 보류를 사유로 넘긴다. 원본 PC만 꺼졌으면 켜져 있는 담당 동이 먼저 마감한다.
        self.lose()
        self.assertEqual([len(b["by"]) for b in self.view()["blockers"]], [1, 0])
        self.receive()
        self.lose(node=card["node_id"])
        self.assertEqual(([u["node"] for u in self.view()["unchecked"]], [len(b["by"]) for b in self.view()["blockers"]]),
                         ([card["node_id"]], [1, 1]))
        pull_b()
        responsible = next(p for p in view["sources"] if p["home"] == B)
        self.assertEqual(responsible["status"], "TRANSFER_PENDING")
        with self.assertRaisesRegex(core.UserError, B):
            close.close_day(self.hq, DAY)
        accept_at_b()
        self.assertEqual(close.day_summary(b, DAY)["peer"]["combined"]["levied"], 15000)
        self.assertEqual(peer_close.outbound(self.dong, A)["days"], [])
        close.close_day(b, DAY)
        pull_b()
        self.assertEqual(self.view()["blockers"], [])
        close.close_day(self.hq, DAY)

        def reclose(con):  # 첫 화면 '처리할 일'
            item = next(i for i in ops.pending(con)["items"] if i["key"] == "reclose_days")
            return item["count"], item["oldest"]
        self.assertEqual((reclose(self.hq), reclose(b)), ((0, None), (0, None)))
        service.add_payment(self.dong, rid, {"amount": 7000, "method": "현장 현금", "paid_on": DAY})
        self.receive()
        pull_b()  # B는 아직 정정 전 숫자만 확인했다.
        self.assertEqual((reclose(self.hq), reclose(b)), ((1, DAY), (0, None)))
        self.assertEqual(self.view()["by_dong"][B]["paid"], 7000)
        with self.assertRaisesRegex(core.UserError, B):
            close.close_day(self.hq, DAY)
        accept_at_b()
        self.assertEqual(reclose(b), (1, DAY))
        close.close_day(b, DAY)
        pull_b()
        self.assertEqual((self.view()["combined"]["total"], self.view()["blockers"]), (1, []))
        self.assertEqual((reclose(self.hq), reclose(b)), ((1, DAY), (0, None)))
        close.close_day(self.hq, DAY)
        self.assertEqual(reclose(self.hq), (0, None))

    def overrefunded(self, con):
        """납부 → 취소 → 환불 지급 → 원래 납부 기록 정정: 납부 합계가 0보다 작은 '환불 초과 확인 필요' 접수 한 건."""
        rid = self.request(con)
        payments.add_payment(con, rid, {"amount": 2000, "method": "현장 카드", "paid_on": DAY})
        paid = core.one(con, "SELECT id FROM payment WHERE request_id=?", (rid,))["id"]
        intake.cancel_request(con, rid, "", "RESIDENT")
        case = finance.request_refund(con, {"case_id": finance.list_refunds(con, "DRAFT")["rows"][0]["id"]})
        reviewer = core.ACTOR.set("가상검토자")
        try:
            finance.approve_refund(con, case, True, "가상 확인")
        finally:
            core.ACTOR.reset(reviewer)
        finance.pay_refund(con, case, {"method": "현금", "paid_on": DAY})
        payments.void_payment(con, paid, "가상 중복 기록")
        state = core.one(con, "SELECT paid_total, pay_status FROM request WHERE id=?", (rid,))
        self.assertEqual((state["paid_total"], state["pay_status"]), (-2000, "OVERREFUNDED_REVIEW"))
        return rid

    def test_overrefunded_day_is_sent_received_and_closed(self):
        self.overrefunded(self.dong)
        manifest = peer_close.outbound(self.dong, "*")
        day = next(d for d in manifest["days"] if d["work_date"] == DAY)
        self.assertEqual(day["figures"][A]["paid"], -2000)
        self.receive(manifest)
        self.assertEqual(self.view()["sources"][0]["figures"]["paid"], -2000)
        self.assertEqual(close.close_day(self.dong, DAY)["seq"], 1)
        self.receive()
        self.assertEqual((self.view()["combined"]["paid"], self.view()["blockers"]), (-2000, []))
        for bad in ({"paid": -10**13 - 1}, {"total": -1}, {"refund_paid": -1}, {"paid": -1.0}):
            broken = json.loads(json.dumps(manifest))
            next(d for d in broken["days"] if d["work_date"] == DAY)["figures"][A].update(bad)
            with self.assertRaises(peer_close.PeerDataError, msg=str(bad)):
                self.receive(broken)

    def test_overrefunded_day_does_not_stop_the_whole_exchange(self):
        self.overrefunded(self.dong)
        self.request(self.dong)
        self.b[1].listen()
        self.a[1].sync_one(self.node)
        self.assertGreater(peer_records.received_cursor(self.hq, self.node), 0)
        self.assertEqual(peer_sync.status(self.hq)["peers"][0]["state"], "OK")
        self.assertEqual(len(peer_sync.shared_records(self.hq, None, "")), 2)

    def test_previous_close_protocol_is_explicitly_a_version_mismatch(self):
        manifest = peer_close.outbound(self.dong, "*")
        manifest["v"] = 1
        with self.assertRaisesRegex(peer_close.PeerDataError, "버전"):
            self.receive(manifest)

    def test_without_sharing_existing_solo_round_is_idempotent_and_field_scope_is_private(self):
        self.receive()
        self.assertIsNone(close.day_summary(self.hq, DAY, crew_id="")["peer"])
        peer_sync.configure(self.hq, {"enabled": False})
        service.save_settings(self.hq, {"close_approval_required": False})
        self.assertIsNone(self.view())
        first = close.close_day(self.hq, DAY, client_req_id="fixture-close")
        self.assertFalse(first["approval_required"])
        self.assertEqual(close.close_day(self.hq, DAY, client_req_id="fixture-close"), first)


if __name__ == "__main__":
    unittest.main(verbosity=2)
