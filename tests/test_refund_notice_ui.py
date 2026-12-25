"""가상 접수와 실제 PC 서버로 환불 화면의 안내 확인: 납부 뒤 취소 환불을 신청한 뒤 수납 기록이 정정되면
결재 전에 안내가 뜨고 [결재] 단추가 사라지며, 취소하면 지금 금액의 '신청 전' 건이 바로 생긴다.
자동으로 생긴 '신청 전' 건의 취소 창에는 밤 점검 때 다시 생긴다는 안내가 있다.

실행: python tests/test_refund_notice_ui.py  (Playwright Chromium, CHROME=브라우저 경로)
"""
import json
import os
from pathlib import Path

from playwright.sync_api import expect, sync_playwright
from support.browser import launch_browser
from support.pc_api import api
from support.servers import ROOT
from support.servers import pc_server

PASSWORD = "refund-notice-ui-test-only-123"
CHANGED = "refund-notice-ui-changed-123"


def shot(page, name):
    if os.environ.get("DG_TEST_DIR"):
        folder = Path(os.environ["DG_TEST_DIR"]) / "shots"
        folder.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=folder / f"{name}.png")


def refund_row(page, receipt_no):
    return page.locator("tr").filter(has=page.get_by_role("link", name=receipt_no, exact=True))


def main():
    with pc_server() as url, sync_playwright() as pw:
        browser = launch_browser(pw)
        admin = browser.new_context(service_workers="block")
        lead = browser.new_context(service_workers="block")
        for ctx in (admin, lead):
            ctx.route("**/*", lambda route: route.continue_() if route.request.url.startswith(url) else route.abort())
        try:
            api(admin, url, "setup", {"username": "refund_admin", "display_name": "가상 관리자", "password": PASSWORD})
            api(admin, url, "dongs", {"name": "환불가상동"})
            api(admin, url, "users", {"username": "refund_lead", "display_name": "가상 팀장", "role": "LEAD", "password": PASSWORD})
            api(lead, url, "login", {"username": "refund_lead", "password": PASSWORD})
            api(lead, url, "password", {"old": PASSWORD, "password": CHANGED})

            fee = next(r for r in json.loads((ROOT / "data/fee_table.json").read_text(encoding="utf-8"))["rows"]
                       if r["status"] == "CONFIRMED" and r["price"] > 0)
            price = fee["price"]
            created = api(admin, url, "requests", {"name": "가상 신청인", "phone": "01000003344", "address": "가상구 검증로 20",
                          "dong": "환불가상동", "planned_date": "2098-01-01", "items": [{"fee_rate_id": fee["id"], "qty": 2}]})
            rid, receipt = created["id"], created["receipt_no"]
            for _ in range(2):  # 한 개 값씩 두 번 납부(하나를 나중에 정정)
                api(admin, url, f"requests/{rid}/payments", {"amount": price, "method": "현장 카드"})
            api(admin, url, f"requests/{rid}/cancel", {"code": "RESIDENT", "reason": ""})
            draft = api(admin, url, "refunds?status=DRAFT")["rows"]
            assert [(c["cause"], c["amount"]) for c in draft] == [("CANCELLED", 2 * price)], draft
            case = api(admin, url, "refunds/request", {"case_id": draft[0]["id"]})

            # 바뀐 것이 없을 때: 팀장에게 [결재]가 보이고 안내는 없다.
            page = lead.new_page()
            page.goto(url + "#/refunds", wait_until="domcontentloaded")
            row = refund_row(page, receipt)
            expect(row.get_by_role("button", name="결재", exact=True)).to_be_visible()
            expect(row.get_by_role("alert")).to_have_count(0)

            # 납부 기록 하나를 정정 → 남은 납부액이 신청한 환불액보다 적다.
            paid = [p for p in api(admin, url, f"requests/{rid}")["payment"]["records"] if not p["void_reason"]]
            api(admin, url, f"payments/{paid[-1]['id']}/void", {"reason": "가상 중복 기록"})
            page.reload(wait_until="domcontentloaded")
            row = refund_row(page, receipt)
            notice = row.get_by_role("alert")
            expect(notice).to_contain_text("남은 납부 확인 금액")
            expect(notice).to_contain_text(f"{price:,}원")
            expect(row.get_by_role("button", name="결재", exact=True)).to_have_count(0)
            # 반려 창에도 어느 건인지(접수번호·사유·금액·신청자)가 보인다.
            row.get_by_role("button", name="반려", exact=True).click()
            dialog = page.get_by_role("dialog", name=f"환불 반려 · {receipt}")
            expect(dialog).to_contain_text(f"납부 뒤 취소 {2 * price:,}원 · 신청 refund_admin")
            shot(page, "refund-reject")
            dialog.get_by_role("button", name="취소", exact=True).click()
            # 화면을 거치지 않은 결재 요청도 같은 기준으로 거절한다.
            refused = lead.request.post(url + f"api/refunds/{case['id']}/approve",
                                        data={"note": ""}, headers={"X-DG-CSRF": "1"})
            assert refused.status == 400 and "남은 납부 확인 금액" in refused.text(), (refused.status, refused.text())

            # 접수 담당 화면에서 취소 → 지금 금액의 '신청 전' 건이 바로 생겨 다시 신청할 수 있다.
            page = admin.new_page()
            page.goto(url + "#/refunds", wait_until="domcontentloaded")
            row = refund_row(page, receipt)
            expect(row.get_by_role("alert")).to_contain_text("남은 납부 확인 금액")
            row.get_by_role("button", name="취소", exact=True).click()
            dialog = page.get_by_role("dialog", name=f"환불 건 취소 · {receipt}")
            expect(dialog).to_contain_text(f"납부 뒤 취소 {2 * price:,}원 · 신청 refund_admin")
            expect(dialog.get_by_text("다시 생깁니다")).to_have_count(0)  # 신청한 건의 취소에는 '신청 전' 안내가 없다
            dialog.get_by_label("취소 사유").fill("가상 수납 기록 정정")
            dialog.get_by_role("button", name="취소 기록", exact=True).click()
            row = refund_row(page, receipt)
            expect(row).to_have_count(1)
            expect(row).to_contain_text("신청 전")
            expect(row).to_contain_text(f"{price:,}원")
            expect(row.get_by_role("alert")).to_have_count(0)
            expect(row.get_by_role("button", name="신청", exact=True)).to_be_visible()
            again = api(admin, url, "refunds?status=OPEN")["rows"]
            assert [(c["status"], c["cause"], c["amount"]) for c in again] == [("DRAFT", "CANCELLED", price)], again

            # 자동으로 생긴 '신청 전' 건의 취소 창: 다시 생긴다는 것과 없애는 방법을 미리 알린다. 취소하면 그날은 목록에서 빠진다.
            row.get_by_role("button", name="취소", exact=True).click()
            dialog = page.get_by_role("dialog", name=f"환불 건 취소 · {receipt}")
            expect(dialog).to_contain_text(f"납부 뒤 취소 {price:,}원 · 자동 생성")
            shot(page, "refund-void-draft")
            note = dialog.get_by_role("note")
            expect(note).to_contain_text("밤 점검 때 다시 생깁니다")
            expect(note).to_contain_text("수납 기록")
            dialog.get_by_label("취소 사유").fill("가상 확인 뒤 다시 처리")
            dialog.get_by_role("button", name="취소 기록", exact=True).click()
            expect(refund_row(page, receipt)).to_have_count(0)
            assert api(admin, url, "refunds?status=OPEN")["rows"] == []

            # 납부한 접수를 취소한 직후의 안내는 환불 화면의 절차(신청 → 결재 → 지급 기록)와 같다.
            paid = api(admin, url, "requests", {"name": "가상 신청인", "phone": "01000003345", "address": "가상구 검증로 21",
                       "dong": "환불가상동", "planned_date": "2098-01-01", "items": [{"fee_rate_id": fee["id"], "qty": 1}]})
            api(admin, url, f"requests/{paid['id']}/payments", {"amount": price, "method": "현장 카드"})
            page.goto(url + "#/request/" + paid["id"])
            page.get_by_role("button", name="접수 취소", exact=True).click()
            dialog = page.get_by_role("dialog", name="접수 취소")
            dialog.get_by_label("취소 사유").select_option("RESIDENT")
            dialog.get_by_role("button", name="취소 기록", exact=True).click()
            alert = page.locator(".toast.bad").filter(has_text=paid["receipt_no"])
            expect(alert).to_contain_text("환불 목록에서 신청 → 결재 → 지급 기록을 남기세요")
            shot(page, "cancel-refund-toast")
            print("실HTTP UI 통과: 환불 목록 안내·[결재] 숨김·결재 거절, 취소 뒤 지금 금액으로 다시 신청할 건, '신청 전' 취소 안내")
        finally:
            lead.close()
            admin.close()
            browser.close()


if __name__ == "__main__":
    main()
