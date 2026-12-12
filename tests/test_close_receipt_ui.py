"""격리된 PC 업무 화면에서 일일마감 확인증의 회차·수신·복구 상태를 검증한다."""
from contextlib import ExitStack
from datetime import date, timedelta
import os
from pathlib import Path
import tempfile
import unittest
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright
from test_peer_offices import Office


def entry(label="가상 본청", state="PENDING", **fields):
    return {"label": label, "dong": "가상A동", "state": state, "local_round": 1, "confirmed_round": 0,
            "missing_rounds": [], "conflict_rounds": [], "pending_rounds": [], "confirmed_rounds": [],
            **fields}


class CloseReceiptUI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        stack = ExitStack()
        cls.addClassCleanup(stack.close)
        temp = stack.enter_context(tempfile.TemporaryDirectory(prefix="dg-close-receipt-ui-"))
        cls.office = Office(Path(temp) / "office", "가상 동 PC", "가상A동")
        stack.enter_context(cls.office.running())
        pw = stack.enter_context(sync_playwright())
        cls.browser = stack.enter_context(pw.chromium.launch(
            executable_path=os.environ.get("CHROME") or pw.chromium.executable_path))
        cls.today = cls.office.api("bootstrap")["today"]
        cls.older = (date.fromisoformat(cls.today) - timedelta(days=3)).isoformat()

    def setUp(self):
        context = self.browser.new_context(service_workers="block")
        self.addCleanup(context.close)
        address = f"http://127.0.0.1:{self.office.ui_port}/"
        key, value = self.office.cookie.split("=", 1)
        context.add_cookies([{"name": key, "value": value, "url": address}])
        self.page = context.new_page()
        self.address = address
        self.summaries = {}
        self.archives = {}
        self.hold_next = False
        self.held = []
        self.page.route("**/api/close?*", self.serve_close)

    def serve_close(self, route):
        day = parse_qs(urlsplit(route.request.url).query)["date"][0]
        data = self.office.api("close?date=" + day)
        if day in self.archives:
            data["peer"] = None
            if self.archives[day]:
                data["receipt_archive"] = self.archives[day]
        else:
            data["peer"].update(self.summaries[day])
        if self.hold_next:
            self.hold_next = False
            self.held.append((route, data))
        else:
            route.fulfill(json=data)

    def show(self, rows, *, day=None, hq=False, local_round=1):
        self.summaries[day or self.today] = {
            "hq": hq, "receipt_status": {"local_round": local_round, "entries": rows}}

    def open_close(self):
        self.page.goto(self.address + "#/close")
        return self.page.get_by_role("region", name="마감 확인증", exact=True)

    def test_district_rounds_refresh_and_date_without_discarding_operator_input(self):
        self.show([entry(pending_rounds=[1], unexpected="노출 금지 시험값")])
        self.show([entry(state="LEGACY", local_round=2)], day=self.older, local_round=2)
        panel = self.open_close()
        expect(panel).to_contain_text(self.today)
        expect(panel).to_contain_text("본청 수신 대기")
        expect(panel).not_to_contain_text("노출 금지 시험값")
        expect(self.page.get_by_role("button", name="마감 기록", exact=True)).to_be_enabled()
        memo = self.page.get_by_placeholder("마감 메모")
        memo.fill("가상 작성 중인 메모")
        refresh = self.page.get_by_role("button", name="수신 상태 새로고침")
        self.show([entry(state="CONFIRMED", confirmed_round=1, confirmed_rounds=[1])])
        refresh.focus()
        refresh.press("Enter")
        expect(panel).to_contain_text("양쪽 서명 확인")
        expect(refresh).to_be_focused()
        expect(memo).to_have_value("가상 작성 중인 메모")
        self.show([entry(state="UNSUPPORTED")])
        self.hold_next = True
        with self.page.expect_request("**/api/close?*"):
            refresh.click()
        memo.focus()
        route, data = self.held.pop()
        route.fulfill(json=data)
        expect(panel).to_contain_text("상대 PC 업데이트 필요")
        expect(memo).to_be_focused()
        expect(memo).to_have_value("가상 작성 중인 메모")
        self.page.get_by_label("수거일", exact=True).fill(self.older)
        expect(panel).to_contain_text(self.older)
        expect(panel).to_contain_text("확인증 발급 전 마감")
        expect(panel).not_to_contain_text("업데이트 필요")

    def test_head_office_sees_missing_and_different_rounds_with_existing_actions(self):
        self.show([
            entry("가상A동 PC", "CONFLICT", local_round=4, confirmed_round=3, missing_rounds=[2],
                  conflict_rounds=[3], pending_rounds=[4], confirmed_rounds=[1]),
            entry("가상B동 PC", "MISSING", dong="가상B동", local_round=1, confirmed_round=3,
                  missing_rounds=[2, 3], confirmed_rounds=[1]),
            entry("가상C동 PC", "NO_ROUND", dong="가상C동", local_round=0),
            entry("가상D동 PC", "INVALID", dong="가상D동", local_round=5, confirmed_round=5,
                  confirmed_rounds=[1, 5]),
        ], hq=True)
        panel = self.open_close()
        conflict = panel.get_by_role("row").filter(has_text="가상A동 PC")
        expect(conflict).to_contain_text("같은 회차 내용 불일치")
        expect(conflict).to_contain_text("동 장부 누락 2회차")
        expect(conflict).to_contain_text("내용 불일치 3회차")
        expect(conflict).to_contain_text("수신 대기 4회차")
        missing = panel.get_by_role("row").filter(has_text="가상B동 PC")
        expect(missing).to_contain_text("복구 누락")
        expect(missing).to_contain_text("동 장부 누락 2~3회차")
        expect(missing).not_to_contain_text("3회차까지")
        expect(panel.get_by_role("row").filter(has_text="가상C동 PC")).to_contain_text("확인할 마감 없음")
        invalid = panel.get_by_role("row").filter(has_text="가상D동 PC")
        expect(invalid).to_contain_text("보관한 확인증 서명 확인 필요")
        expect(invalid).not_to_contain_text("최근 5회차")
        expect(invalid).not_to_contain_text("양쪽 서명 확인")
        expect(self.page.get_by_role("button", name="마감 기록", exact=True)).to_be_enabled()
        self.page.set_viewport_size({"width": 390, "height": 840})
        contents, available = panel.locator(".tablewrap").evaluate(
            "el => [el.scrollWidth, el.clientWidth]")
        self.assertLessEqual(contents, available + 1)

    def test_earlier_responses_and_solo_visibility(self):
        self.summaries[self.today] = {"receipt_status": None}
        panel = self.open_close()
        expect(self.page.get_by_role("region", name="동별 공유 마감")).to_be_visible()
        expect(panel).to_have_count(0)
        self.show([], local_round=2)
        self.page.get_by_role("button", name="수신 상태 새로고침").click()
        expect(panel).to_contain_text("동 장부 최근 2회차")
        expect(panel).to_contain_text("본청 PC 연결 대기")
        expect(panel).not_to_contain_text("양쪽 서명 확인")
        self.archives[self.older] = None
        self.page.get_by_label("수거일", exact=True).fill(self.older)
        expect(self.page.get_by_placeholder("마감 메모")).to_be_visible()
        expect(self.page.get_by_role("region", name="동별 공유 마감")).to_have_count(0)
        expect(panel).to_have_count(0)

    def test_disabled_district_keeps_its_archive_without_active_sharing_controls(self):
        archive = {"scope": "가상A동", "hq": False, "work_date": self.today, "receipt_status": {
            "local_round": 3, "entries": [
                entry("이전에 확인한 본청", "CONFIRMED", local_round=3, confirmed_round=2, confirmed_rounds=[1, 2]),
                entry("이 PC", "LOCAL_ONLY", local_round=3, pending_rounds=[3]),
            ]}}
        self.archives.update({self.today: archive, self.older: None})
        self.page.set_viewport_size({"width": 390, "height": 840})
        panel = self.open_close()
        expect(panel).to_contain_text("가상A동 장부에 보관된 확인 이력")
        expect(panel).to_contain_text(self.today)
        prior = panel.get_by_role("row").filter(has_text="이전에 확인한 본청")
        expect(prior).to_contain_text("최근 2회차")
        expect(prior).to_contain_text("양쪽 서명 확인")
        local = panel.get_by_role("row").filter(has_text="이 PC")
        expect(local).to_contain_text("동 보관 중")
        expect(local).to_contain_text("동 보관 3회차")
        expect(panel).not_to_contain_text("대기")
        expect(self.page.get_by_role("region", name="동별 공유 마감")).to_have_count(0)
        refresh = self.page.get_by_role("button", name="수신 상태 새로고침")
        expect(refresh).to_have_count(0)
        expect(self.page.get_by_role("button", name="마감 기록", exact=True)).to_be_enabled()
        contents, available = panel.locator(".tablewrap").evaluate("el => [el.scrollWidth, el.clientWidth]")
        self.assertLessEqual(contents, available + 1)
        day = self.page.get_by_label("수거일", exact=True)
        day.fill(self.older)
        expect(panel).to_have_count(0)
        del self.archives[self.today]
        self.show([entry(pending_rounds=[1])])
        day.fill(self.today)
        expect(panel).to_contain_text("본청 수신 대기")
        self.archives[self.today] = archive
        refresh.click()
        expect(panel).to_contain_text("동 보관 중")
        expect(refresh).to_have_count(0)
        expect(panel).to_be_focused()

    def test_long_receipt_history_fits_the_panel_and_late_date_cannot_replace_new_date(self):
        self.show([entry("가상A동 PC", "PENDING", local_round=100, pending_rounds=list(range(1, 100, 2)))])
        self.show([entry(state="CONFIRMED", local_round=2, confirmed_round=2, confirmed_rounds=[1, 2])],
                  day=self.older, local_round=2)
        self.page.set_viewport_size({"width": 1440, "height": 900})
        panel = self.open_close()
        expect(panel).to_contain_text("99회차")
        scroll_width, client_width = panel.locator(".tablewrap").evaluate(
            "el => [el.scrollWidth, el.clientWidth]")
        self.assertLessEqual(scroll_width, client_width + 1)
        self.hold_next = True
        with self.page.expect_request("**/api/close?*"):
            self.page.get_by_role("button", name="수신 상태 새로고침").click()
        self.page.get_by_label("수거일", exact=True).fill(self.older)
        expect(panel).to_contain_text(self.older)
        stale_route, stale_data = self.held.pop()
        stale_route.fulfill(json=stale_data)
        expect(panel).to_contain_text("양쪽 서명 확인")
        expect(panel).not_to_contain_text("99회차")


if __name__ == "__main__":
    unittest.main(verbosity=2)
