"""두 독립 시험 서버에서 실제 Chrome으로 본청의 마감 보류·동별 숫자·날짜 재조회를 확인한다."""
import datetime as dt
import json
import os
from pathlib import Path
import tempfile
import unittest

from playwright.sync_api import expect, sync_playwright
from test_peer_offices import Office, ROOT


def open_close(browser, office):
    context = browser.new_context(service_workers="block")
    key, value = office.cookie.split("=", 1)
    url = f"http://127.0.0.1:{office.ui_port}/"
    context.add_cookies([{"name": key, "value": value, "url": url}])
    page = context.new_page()
    page.goto(url + "#/close")
    return page


class PeerCloseUI(unittest.TestCase):
    def test_scoped_figures_dates_and_hold_on_real_offices(self):
        with tempfile.TemporaryDirectory(prefix="dg-close-browser-") as temp, sync_playwright() as pw:
            hq = Office(Path(temp) / "hq", "가상 본청", "*")
            dong = Office(Path(temp) / "dong", "가상 A동 PC", "가상A동")
            with (hq.running(), dong.running(),
                  pw.chromium.launch(executable_path=os.environ.get("CHROME") or pw.chromium.executable_path) as browser):
                day = hq.api("bootstrap")["today"]
                old = (dt.date.fromisoformat(day) - dt.timedelta(days=90)).isoformat()
                dong.approve(hq, "가상A동")
                hq.approve(dong, "가상A동")
                for name in ("가상A동", "가상B동"):
                    dong.api("requests", {"name": "가상 신청", "phone": "01000000000", "address": "가상 시험로",
                             "dong": name, "planned_date": day, "items": [{"name": "가상 시험품", "qty": 1}]})
                self.assertEqual(hq.pull(dong), "OK")
                page = open_close(browser, hq)
                panel = page.get_by_role("region", name="동별 공유 마감")
                expect(panel).to_be_visible()
                source = panel.get_by_role("row").filter(has_text=dong.label)
                expect(source).to_contain_text("가상A동")
                expect(source).to_contain_text("마감 전")
                expect(source).to_contain_text(day)
                expect(panel).to_contain_text("최근 확인")
                expect(panel).not_to_contain_text("가상B동")
                expect(page.get_by_role("button", name="마감 기록", exact=True)).to_be_disabled()
                memo = page.get_by_placeholder("마감 메모")
                memo.fill("가상 보류 후 기록")
                dong.api("close", {"date": day})
                self.assertEqual(hq.pull(dong), "OK")
                panel.get_by_role("button", name="수신 상태 새로고침").click()
                expect(memo).to_have_value("가상 보류 후 기록")
                expect(source).to_contain_text("이월 1건")
                expect(page.get_by_role("button", name="마감 기록", exact=True)).to_be_enabled()
                page.get_by_label("수거일", exact=True).fill(old)
                expect(panel).to_contain_text(old)
                expect(source).to_contain_text("받은 자료 없음")
                self.assertEqual(hq.pull(dong), "OK")
                panel.get_by_role("button", name="수신 상태 새로고침").click()
                expect(source).to_contain_text("업무·마감 없음")
                expect(source).to_contain_text(old)
                expect(source).not_to_contain_text("이월 1건")
                page.get_by_role("button", name="마감 기록", exact=True).click()
                page.get_by_role("dialog").get_by_role("button", name="마감 기록", exact=True).click()
                expect(page.get_by_role("button", name="마감 다시 기록")).to_be_visible()

    def test_transferred_amount_and_destination_confirmation_in_chrome(self):
        with tempfile.TemporaryDirectory(prefix="dg-transfer-browser-") as temp, sync_playwright() as pw:
            hq = Office(Path(temp) / "hq", "가상 본청", "*")
            a = Office(Path(temp) / "a", "가상 원본 PC", "가상A동")
            b = Office(Path(temp) / "b", "가상 담당 PC", "가상B동")
            with (hq.running(), a.running(), b.running(),
                  pw.chromium.launch(executable_path=os.environ.get("CHROME") or pw.chromium.executable_path) as browser):
                for left, right in ((hq, a), (hq, b), (a, b)):
                    left.approve(right, right.scope)
                    right.approve(left, left.scope)
                day = a.api("bootstrap")["today"]
                fees = json.loads((ROOT / "data/fee_table.json").read_text(encoding="utf-8"))["rows"]
                rate = next(f for f in fees if f["price"] == 15000 and f["status"] == "CONFIRMED")
                rid = a.api("requests", {"name": "가상 이관", "phone": "01000000000", "address": "가상 시험로",
                    "planned_date": day, "dong": a.scope, "items": [{"fee_rate_id": rate["id"], "qty": 1}]})["id"]
                a.api("requests/bulk", {"action": "dong", "ids": [rid], "dong": b.scope, "reason": "가상 담당 변경"})
                for receiver, sender in ((b, a), (hq, a), (hq, b)):
                    self.assertEqual(receiver.pull(sender), "OK")
                central, responsible = open_close(browser, hq), open_close(browser, b)
                panel = central.get_by_role("region", name="동별 공유 마감")
                amounts = panel.get_by_role("table", name="담당 동별 합계").get_by_role("row").filter(has_text=b.scope)
                expect(amounts).to_contain_text("접수 1건")
                expect(amounts).to_contain_text("15,000원")
                expect(panel).to_contain_text("가상B동 마감 전")
                record = central.get_by_role("button", name="마감 기록", exact=True)
                expect(record).to_be_disabled()
                expect(responsible.get_by_role("region", name="동별 공유 마감")).to_contain_text("원본 PC에 요청")
                responsible.get_by_role("button", name="마감 기록", exact=True).click()
                responsible.get_by_role("dialog").get_by_role("button", name="마감 기록", exact=True).click()
                expect(responsible.get_by_role("button", name="마감 다시 기록")).to_be_visible()
                for _ in range(2):
                    self.assertEqual(hq.pull(b), "OK")
                    panel.get_by_role("button", name="수신 상태 새로고침").click()
                    expect(record).to_be_enabled()
                    expect(amounts).to_contain_text("접수 1건")
                    expect(amounts).to_contain_text("15,000원")
                receipts = central.get_by_role("region", name="마감 확인증")
                central_row = receipts.get_by_role("row").filter(has_text=b.label)
                expect(central_row).to_contain_text("양쪽 서명 확인")
                expect(central_row).to_contain_text("최근 1회차")
                self.assertEqual(b.pull(hq), "OK")
                responsible.get_by_role("button", name="수신 상태 새로고침").click()
                district_row = responsible.get_by_role("region", name="마감 확인증").get_by_role("row").filter(has_text=hq.label)
                expect(district_row).to_contain_text("양쪽 서명 확인")
                expect(district_row).to_contain_text("최근 1회차")


if __name__ == "__main__":
    unittest.main(verbosity=2)
