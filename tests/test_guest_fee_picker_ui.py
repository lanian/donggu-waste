"""미등록 휴대폰이 오프라인에서 공식 규격과 수기 품목을 함께 계산·저장한다."""
import base64
import os
import re
import unittest

from playwright.sync_api import expect, sync_playwright

from test_review_ui import mobile_server
from test_workflow_mobile import open_mobile, route, seed


class GuestFeePickerTests(unittest.TestCase):
    def test_intake_draft_and_added_collection(self):
        with mobile_server() as url, sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.getenv("CHROME") or pw.chromium.executable_path)
            try:
                ctx, page = open_mobile(browser, url)
                dates = seed(page, {}, registered=False)
                work = dict(schema="dg.guest-work/1", work_date=dates["today"], crew="가상팀", crew_id="mock",
                            assign_ver=1, issue_no=31, ticket="fee-test-ticket",
                            return_key=base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip("="),
                            stops=[dict(seq=1, dong="가상동", address="가상길 1",
                                        items=[dict(name="원래 접수품", spec="", qty=1, unit="개")])])
                page.evaluate("async x=>(await import('./store.js')).putSecure('guestList', x)", work)
                route(page, "#/guest-list")
                ctx.set_offline(True)
                page.get_by_role("button", name="현장 접수 추가").click()
                for label, value in (("신청인", "가상"), ("연락처", "01000009999"), ("배출 주소", "가상 주소"),
                                     ("품목명", "ㅇㅈ")):
                    page.get_by_label(label, exact=True).fill(value)
                page.get_by_role("button", name=re.compile("고정식 의자")).click()
                page.get_by_label("품목 수량", exact=True).fill("3")
                expect(page.get_by_text("예상 수수료 (감면 전) · 6,000원")).to_be_visible()
                page.get_by_role("button", name="규격 다시 선택").click()
                page.get_by_role("button", name=re.compile("회전식 의자")).click()
                page.get_by_role("button", name="품목 추가", exact=True).click()
                second = page.get_by_label("품목명", exact=True).last
                second.fill("식탁")
                page.get_by_role("button", name=re.compile("6인용 이상.*대리석.*단가 확인 대기")).click()
                summary = "예상 수수료 (감면 전) · 단가 확인 대기 1종 · 확정 소계 9,000원"
                expect(page.get_by_text(summary)).to_be_visible()
                second.fill("가상 미분류품")
                manual_qty = page.get_by_label("품목 수량", exact=True).last
                manual_qty.fill("1.0")
                expect(page.get_by_text("품목 수량은 1~9999 사이의 정수로 입력하세요.")).to_be_visible()
                manual_qty.fill("1")
                page.get_by_role("button", name="배차로 돌아가기").click()
                page.get_by_role("button", name="입력 중인 현장 접수 이어쓰기").click()
                expect(page.get_by_text(summary)).to_be_visible()
                page.get_by_role("button", name="현장 접수 저장").click()

                page.get_by_role("button", name="1번 수거 결과 기록").click()
                page.get_by_role("button", name="현장 품목 추가").click()
                added_row = page.locator("fieldset.pickup-added-item")
                added_row.get_by_label("품목명", exact=True).fill("장롱")
                added_row.get_by_role("button", name=re.compile("120cm 이상")).click()
                added_row.get_by_label("품목 수량", exact=True).fill("2")
                expect(added_row.get_by_text("남음 1쪽", exact=True)).to_be_visible()
                added_row.get_by_label("품목명", exact=True).fill("깨진 유리")
                added_row.get_by_role("button", name=re.compile("흙, 깨진 유리")).click()
                expect(added_row.get_by_text("남음 20ℓ당 1", exact=True)).to_be_visible()
                page.get_by_label("품목명", exact=True).fill("의자")
                page.get_by_role("button", name=re.compile("고정식 의자")).click()
                page.get_by_label("품목 수량", exact=True).fill("2")
                collected = added_row.get_by_label("추가 품목 수거 수량")
                collected.fill("3")
                page.get_by_role("button", name="수거 결과 저장", exact=True).click()
                expect(collected).to_be_focused()
                expect(collected).to_have_attribute("aria-invalid", "true")
                collected.fill("0")
                expect(added_row.get_by_text("남음 2개", exact=True)).to_be_visible()
                expect(page.get_by_text("추가 품목 예상액 (감면 전) · 4,000원")).to_be_visible()
                page.get_by_label("변동·미수거 사유").fill("가상 미배출")
                page.get_by_role("button", name="수거 결과 저장").click()
                expect(page.get_by_role("button", name="현장 접수 추가")).to_be_visible()
                entries = page.evaluate("async ()=>(await (await import('./store.js')).getSecure('guestWorkJournal'))[0].entries")
                chosen, manual = entries[0]["items"]
                self.assertEqual(chosen["fee_rate_id"], "f-5818712002")
                self.assertEqual(chosen["qty"], 3)
                self.assertEqual(manual, {"name": "가상 미분류품", "qty": 1})
                added, = entries[1]["additions"]
                self.assertEqual((added["fee_rate_id"], added["fee_version_id"], added["qty"], added["collected"]),
                                 ("f-1a2558f304", chosen["fee_version_id"], 2, 0))
                self.assertNotIn("unit_price", added)
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
