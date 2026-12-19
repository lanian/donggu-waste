"""오늘 현황·접수 목록·마감의 날짜 범위와 결과 가져오기 빈 화면을 실제 업무 경로로 확인한다."""
from contextlib import ExitStack
from datetime import date, timedelta
import json
import os
from pathlib import Path
import re
import unittest

from playwright.sync_api import expect, sync_playwright
from test_dong_work_e2e import api
from support.servers import pc_server


class OfficeWorkflowUI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        stack = ExitStack()
        cls.addClassCleanup(stack.close)
        cls.url = stack.enter_context(pc_server())
        pw = stack.enter_context(sync_playwright())
        browser = stack.enter_context(pw.chromium.launch(executable_path=os.environ.get("CHROME") or pw.chromium.executable_path))
        cls.ctx = browser.new_context(service_workers="block", viewport={"width": 1440, "height": 900})
        stack.callback(cls.ctx.close)
        def call(path, body=None):
            return api(cls.ctx, cls.url, path, body)

        call("setup", {"username": "review_office", "display_name": "가상 업무 담당", "password": "office-test-12345"})
        today = date.fromisoformat(call("bootstrap")["today"])
        cls.day = (today - timedelta(days=(today.weekday() - 1) % 7 or 7)).isoformat()
        other = (date.fromisoformat(cls.day) - timedelta(days=1)).isoformat()
        cls.dong = "가상조회동"
        did = call("dongs", {"name": cls.dong})["id"]
        crew = call("crews", {"name": "가상 업무팀"})["id"]
        call("settings", {"external": {"travel_method": "ESTIMATE"}})
        fees = json.loads((Path(__file__).resolve().parents[1] / "data/fee_table.json").read_text(encoding="utf-8"))
        rate = next(row["id"] for row in fees["rows"] if row["status"] == "CONFIRMED" and row.get("price", 0) > 0)
        records = [call("requests", {"name": name, "address": f"가상로 {i + 1}", "phone": "01000000000",
                                     "planned_date": day, "dong": cls.dong, "lat": 35.15 + i / 1000, "lon": 126.92,
                                     "items": [{"fee_rate_id": rate, "qty": 1}]})
                   for i, (name, day) in enumerate([("가상완료", cls.day), ("가상배정가", cls.day), ("가상배정나", cls.day),
                                                    ("가상대기", cls.day), ("가상취소", cls.day), ("가상이전", other)])]
        call("assign", {"date": cls.day, "plan": {crew: [{"request_id": r["id"]} for r in records[1:3]]}})
        call("numbered-labels/receive", {"start": "0001", "end": "0001", "dong_id": did, "received_on": cls.day})
        rid = records[0]["id"]
        full = call("requests/" + rid)
        call(f"requests/{rid}/collection", {"req_ver": full["req_ver"], "basis": full["collection"]["basis"],
                                           "collected_on": cls.day, "items": [{"line_id": full["items"][0]["line_id"], "qty": 1}],
                                           "labels_checked": True, "client_req_id": "review-office-done"})
        call("requests/" + records[4]["id"] + "/cancel", {"reason": "가상 취소", "code": "OTHER"})
        cls.expected = {r["receipt_no"] for r in records[:4]}

    def setUp(self):
        self.page = self.ctx.new_page()
        self.addCleanup(self.page.close)

    def home_day(self, day):
        self.page.goto(self.url + "#/home")
        picker = self.page.get_by_label("기준일", exact=True)
        picker.fill(day)
        expect(self.page.locator(".workflow-date")).to_have_text(day + " 기준")

    def test_home_receipt_numbers_follow_selected_date(self):
        page = self.page
        page.goto(self.url + "#/requests")
        page.locator("#rq-q").fill("가상이전")
        page.get_by_role("button", name="검색", exact=True).click()
        expect(page.get_by_text("가상이전", exact=True)).to_be_visible()
        page.get_by_role("checkbox", name=re.compile("고르기")).last.check()
        for district in (False, True):
            with self.subTest(district=district):
                self.home_day(self.day)
                if district:
                    page.locator(".today-dongs").get_by_role("link", name=self.dong, exact=True).click()
                else:
                    card = page.locator(".dash-kpis").get_by_role("link", name=re.compile("수거 예정"))
                    expect(card.locator(".v")).to_have_text("4건")
                    card.click()
                expect(page.get_by_label("접수 조회 범위")).to_contain_text(self.day)
                expect(page.get_by_label("접수 조회 범위")).to_contain_text("취소 제외")
                expect(page.locator("#rq-q")).to_have_value("")
                expect(page.locator(".selbar")).to_be_empty()
                expect(page.locator("td.code a[title]")).to_have_count(4)
                self.assertEqual(set(page.locator("td.code a[title]").evaluate_all("links => links.map(a => a.title)")), self.expected)
        self.home_day("2099-03-04")
        page.locator(".dash-kpis").get_by_role("link", name=re.compile("수거 예정")).click()
        expect(page.get_by_label("접수 조회 범위")).to_contain_text("2099-03-04")
        expect(page.get_by_text("해당 접수가 없습니다.", exact=False)).to_be_visible()

    def test_close_shows_carry_reasons_in_context(self):
        page = self.page
        page.goto(self.url + "#/close?date=" + self.day)
        carry = page.get_by_role("heading", name="마감 이월 대상 3건").locator("..")
        breakdown = carry.get_by_role("group", name="이월 사유별 조회")
        expect(breakdown.get_by_role("button", name="결과 미회수 2건")).to_be_visible()
        breakdown.get_by_role("button", name="미배정 1건").click()
        expect(carry.locator("tbody tr")).to_have_count(1)
        expect(carry.locator("tbody")).to_contain_text("가상대기")
        breakdown.get_by_role("button", name="전체 3건").click()
        expect(carry.locator("tbody tr")).to_have_count(3)
        page.get_by_role("button", name="마감 기록", exact=True).click()
        dialog = page.get_by_role("dialog")
        expect(dialog).to_contain_text("결과 미회수 2건")
        expect(dialog).to_contain_text("미배정 1건")

    def test_empty_conflict_tabs_have_no_null_text(self):
        page = self.page
        page.goto(self.url + "#/results")
        empty = page.get_by_role("heading", name="충돌함 0건").locator("../..")
        for label in ("전체", "현장 요청", "충돌"):
            with self.subTest(tab=label):
                empty.get_by_role("button", name=re.compile("^" + label)).click()
                expect(empty.get_by_text(re.compile(r"확인할 .*없습니다"))).to_be_visible()
                self.assertNotIn("null", empty.inner_text())


if __name__ == "__main__":
    unittest.main()
