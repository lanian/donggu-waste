"""두 독립 시험 서버에서 실제 Chrome으로 본청의 마감 보류·동별 숫자·날짜 재조회를 확인한다."""
import datetime as dt
import json
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright
from support.browser import launch_browser
from test_peer_offices import Office, ROOT
from dgpc import store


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
                  launch_browser(pw) as browser):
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

    def test_unreachable_office_is_closed_with_a_reason_in_chrome(self):
        with tempfile.TemporaryDirectory(prefix="dg-unchecked-browser-") as temp, sync_playwright() as pw:
            hq = Office(Path(temp) / "hq", "가상 본청", "*")
            dong = Office(Path(temp) / "dong", "가상 A동 PC", "가상A동")
            with hq.running():
                with dong.running():
                    day = hq.api("bootstrap")["today"]
                    dong.approve(hq, "가상A동")
                    hq.approve(dong, "가상A동")
                    dong.api("requests", {"name": "가상 신청", "phone": "01000000000", "address": "가상 시험로",
                             "dong": "가상A동", "planned_date": day, "items": [{"name": "가상 시험품", "qty": 1}]})
                    self.assertEqual(hq.pull(dong), "OK")
                self.assertEqual(hq.pull(dong), "WAITING")
                hold = hq.api("close", {"date": day, "unchecked_reason": "가상 고장", "unchecked_nodes": [dong.card["node_id"]]}, status=400)
                self.assertIn("연결", hold["error"])
            with patch.dict(os.environ, DG_STATE=str(hq.root / "state"), DG_DB_KEY="synthetic-peer-office-key",
                            PYTHON_KEYRING_BACKEND="keyring.backends.null.Keyring"):
                con = store.connect()
                con.execute("UPDATE peer_partner SET last_ok=strftime('%Y-%m-%dT%H:%M:%SZ','now','-20 minutes')")
                con.close()
            with hq.running(), launch_browser(pw) as browser:
                self.assertEqual(hq.pull(dong), "WAITING")
                page = open_close(browser, hq)
                panel = page.get_by_role("region", name="동별 공유 마감")
                notice = panel.locator("[data-close-unchecked]")
                for text in ("가상 A동 PC", "마지막 연결", "마감 전 숫자를 합계에 씁니다", "다시 마감할 날"):
                    expect(notice).to_contain_text(text)
                expect(panel).not_to_contain_text("본청 마감 확정 보류")
                record = page.get_by_role("button", name="마감 기록", exact=True)
                expect(record).to_be_enabled()
                record.click()
                expect(page.get_by_text("동 자료를 확인하지 못하고 마감하는 사유를 적으세요.")).to_be_visible()
                field = page.get_by_label("동 자료를 확인하지 못하고 마감하는 사유 (필수)")
                expect(field).to_be_focused()
                field.fill("가상 고장")
                panel.get_by_role("button", name="수신 상태 새로고침").click()
                expect(field).to_have_value("가상 고장")
                shots = Path(os.environ.get("DG_TEST_DIR", temp)) / "shots"
                shots.mkdir(parents=True, exist_ok=True)
                page.screenshot(path=shots / "close-unchecked.png", full_page=True)
                record.click()
                dialog = page.get_by_role("dialog")
                for text in ("동 자료 미확인으로 마감 · 사유: 가상 고장", "가상 A동 PC", "마감 전 숫자를 합계에 씁니다"):
                    expect(dialog).to_contain_text(text)
                page.screenshot(path=shots / "close-unchecked-confirm.png")
                dialog.get_by_role("button", name="동 자료 미확인으로 마감", exact=True).click()
                mark = "동 자료 미확인: 가상 A동 PC · 가상 고장"
                expect(page.get_by_text(f"1회차 · {mark}", exact=True)).to_be_visible()
                expect(page.get_by_role("region", name="마감 확인증")).to_contain_text(f"본청 1회차 · {mark}")
                expect(page.get_by_role("region", name="마감 확인증")).to_contain_text("연결되지 않아 미확인")
                expect(page.get_by_role("button", name="팀장 확인")).to_be_enabled()
                page.get_by_role("button", name="팀장 확인").click()
                expect(page.get_by_role("dialog")).to_contain_text(mark)
                page.get_by_role("dialog").get_by_role("button", name="취소").click()
                page.screenshot(path=shots / "close-unchecked-done.png", full_page=True)
                page.goto(page.url.split("#")[0] + "#/users")
                row = page.locator("table.audit tbody tr").filter(has_text="동 자료 미확인")
                expect(row).to_contain_text("사유: 가상 고장")
                token = hq.api("reports/print", {"kind": "daily", "date": day})["token"]
                page.goto(page.url.split("#")[0] + "print/doc/" + token)
                expect(page.locator("body")).to_contain_text(mark)
                with dong.running():
                    self.assertEqual(hq.pull(dong), "OK")
                    page.goto(f"http://127.0.0.1:{hq.ui_port}/#/close")
                    expect(page.get_by_role("region", name="동별 공유 마감")).to_contain_text("다시 연결된 PC가 있습니다 (가상 A동 PC)")
                    expect(page.get_by_role("button", name="팀장 확인")).to_be_disabled()
                    self.assertEqual(next(i for i in hq.api("pending")["items"] if i["key"] == "reclose_days")["count"], 1)

    def test_leader_is_told_why_the_review_waits_after_the_office_goes_home(self):
        """동이 마감하지 않은 채(그날 업무 없음) 본청 담당자가 정상 기록한 뒤 동 PC가 꺼지면, 팀장에게 막힌 까닭과 누가 무엇을 할지 보인다."""
        self.leader_after_the_office_went_home(closed=False)

    def test_leader_reviews_after_the_office_that_closed_goes_home(self):
        """동이 마감하고 최종 숫자를 보낸 뒤 꺼졌으면 팀장은 사유 없이 확인한다. 화면은 그 PC가 지금 꺼져 있다고 알린다."""
        self.leader_after_the_office_went_home(closed=True)

    def leader_after_the_office_went_home(self, closed):
        with tempfile.TemporaryDirectory(prefix="dg-review-wait-") as temp, sync_playwright() as pw:
            hq = Office(Path(temp) / "hq", "가상 본청", "*")
            dong = Office(Path(temp) / "dong", "가상 A동 PC", "가상A동")
            with hq.running():
                with dong.running():
                    day = hq.api("bootstrap")["today"]
                    dong.approve(hq, "가상A동")
                    hq.approve(dong, "가상A동")
                    if closed:
                        dong.api("close", {"date": day})
                    self.assertEqual(hq.pull(dong), "OK")
                    hq.api("close", {"date": day})
                self.assertEqual(hq.pull(dong), "WAITING")
            with patch.dict(os.environ, DG_STATE=str(hq.root / "state"), DG_DB_KEY="synthetic-peer-office-key",
                            PYTHON_KEYRING_BACKEND="keyring.backends.null.Keyring"):
                con = store.connect()
                con.execute("UPDATE peer_partner SET last_ok=strftime('%Y-%m-%dT%H:%M:%SZ','now','-20 minutes')")
                con.close()
            with hq.running(), launch_browser(pw) as browser:
                self.assertEqual(hq.pull(dong), "WAITING")
                password = "peer-leader-test-123"
                hq.api("users", {"username": "peer_lead", "password": password, "display_name": "가상 팀장", "role": "LEAD"})
                hq.api("login", {"username": "peer_lead", "password": password})   # 여기부터 hq의 세션은 팀장
                hq.api("password", {"old": password, "password": password + "-new"})
                page = open_close(browser, hq)
                if closed:
                    row = page.get_by_role("region", name="동별 공유 마감").get_by_role("row", name=re.compile("^가상 A동 PC"))
                    expect(row).to_contain_text("마감됨 · 지금은 연결되지 않음 (최종 숫자 받음)")
                    expect(row).to_contain_text("마지막 연결")
                    expect(page.locator("[data-close-unchecked]")).to_have_count(0)
                    page.get_by_role("button", name="팀장 확인").click()
                    page.get_by_role("dialog").get_by_role("button", name="확인 기록").click()
                    expect(page.get_by_role("button", name="팀장 확인")).to_have_count(0)
                    self.assertEqual(hq.api(f"close?date={day}")["closed"]["status"], "APPROVED")
                    return
                expect(page.get_by_role("button", name="팀장 확인")).to_be_disabled()
                hint = page.locator("[data-close-hint]")
                expect(hint).to_contain_text("지금은 팀장 확인을 할 수 없습니다")
                expect(hint).to_contain_text("담당자가 사유를 적고 마감을 다시 기록")
                notice = page.locator("[data-close-unchecked]")
                expect(notice).to_contain_text("켤 수 없으면 담당자가 사유를 적고 마감을 기록합니다")
                expect(page.get_by_label("동 자료를 확인하지 못하고 마감하는 사유 (필수)")).to_have_count(0)

    def test_transferred_amount_and_destination_confirmation_in_chrome(self):
        with tempfile.TemporaryDirectory(prefix="dg-transfer-browser-") as temp, sync_playwright() as pw:
            hq = Office(Path(temp) / "hq", "가상 본청", "*")
            a = Office(Path(temp) / "a", "가상 원본 PC", "가상A동")
            b = Office(Path(temp) / "b", "가상 담당 PC", "가상B동")
            with (hq.running(), a.running(), b.running(),
                  launch_browser(pw) as browser):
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
