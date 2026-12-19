"""미등록 휴대폰이 오프라인에서 공식 규격과 수기 품목을 함께 계산·저장한다."""
import base64
import os
import re
import unittest

from playwright.sync_api import expect, sync_playwright

from guest_pickup_checks import work_list
from support.servers import mobile_server
from test_workflow_mobile import open_mobile, route, seed


class GuestFeePickerTests(unittest.TestCase):
    def test_large_draft_filter_limit_and_selection_review(self):
        with mobile_server() as url, sync_playwright() as pw:
            with pw.chromium.launch(executable_path=os.getenv("CHROME") or pw.chromium.executable_path) as browser:
                ctx, page = open_mobile(browser, url)
                page.set_viewport_size({"width": 320, "height": 568})
                page.set_default_timeout(10000)
                try:
                    seed(page, {}, registered=False)
                    route(page, "#/guest-list/intake")
                    for label, value in (("신청인", "가상 접수"), ("연락처", "01000009999"), ("배출 주소", "가상길 1")):
                        page.get_by_label(label, exact=True).fill(value)
                    page.get_by_role("button", name="현장 기록으로 돌아가기").click()
                    page.evaluate("""async () => {
                        const s = await import('./store.js'), groups = await s.getSecure('guestWorkJournal');
                        const g = groups.find(g => g.local_intake), draft = g.intakeDraft || g.draft;
                        draft.values.items = Array.from({length:99}, (_, i) => ({name:'가상 의자 '+(i+1),qty:'1'}));
                        draft.values.items.push({name:'', qty:'1'});
                        await s.putSecure('guestWorkJournal', groups);
                    }""")
                    route(page, "#/guest-list/intake")
                    ctx.set_offline(True)
                    search = page.get_by_role("searchbox", name="담은 품목 찾기", exact=True)
                    expect(search).to_be_visible()
                    search.fill("의자 87")
                    shown = page.get_by_role("group", name="담은 품목", exact=True).locator("fieldset:visible")
                    expect(shown).to_have_count(1)
                    shown.get_by_role("button", name=re.compile("가상 의자 87")).click()
                    shown.get_by_label("품목 수량", exact=True).fill("0")
                    search.fill("찾을 수 없음")
                    expect(shown).to_have_count(0)
                    page.get_by_role("button", name="현장 접수 저장").click()
                    expect(search).to_have_value("")
                    invalid = page.locator("input[aria-invalid=true]:visible")
                    expect(invalid).to_be_focused()
                    invalid.fill("7")
                    search.fill("의자 88")
                    shown.get_by_role("button", name=re.compile("가상 의자 88")).click()
                    shown.get_by_role("button", name="품목 삭제", exact=True).click()
                    expect(search).to_be_focused()
                    expect(shown).to_have_count(0)
                    page.get_by_role("button", name="품목 추가", exact=True).click()
                    page.get_by_role("textbox", name="품목명", exact=True).fill("가상 교체품")
                    page.get_by_role("button", name="여러 품목 담기").click()
                    dialog = page.get_by_role("dialog", name="여러 품목 담기")
                    dialog.get_by_role("button", name="의자", exact=True).click()
                    fixed = dialog.get_by_role("button", name=re.compile("고정식 의자"))
                    rolling = dialog.get_by_role("button", name=re.compile("회전식 의자"))
                    fixed.click()
                    expect(rolling).to_be_disabled()
                    review = dialog.locator("details")
                    expect(review.locator("summary")).to_contain_text("2,000원")
                    review.locator("summary").click()
                    review.get_by_role("button", name=re.compile("고정식 의자.*선택 해제")).click()
                    expect(rolling).to_be_enabled()
                    rolling.click()
                    dialog.get_by_role("button", name="선택한 1개 담기").click()
                    expect(shown).to_have_count(100)
                    page.get_by_role("button", name="품목 추가", exact=True).click()
                    expect(page.get_by_text("품목은 100개까지 추가할 수 있습니다.", exact=True)).to_be_visible()
                    expect(shown).to_have_count(100)
                    page.get_by_role("button", name="현장 접수 저장").click()
                    expect(page.get_by_role("button", name="현장 접수 저장")).to_have_count(0)
                    items = page.evaluate("import('./store.js').then(async s=>(await s.getSecure('guestWorkJournal'))[0].entries[0].items)")
                    self.assertEqual(len(items), 100)
                    self.assertEqual(items[86], {"name":"가상 의자 87", "qty":7})
                    self.assertEqual((items[-1]["name"], items[-1]["qty"]), ("의자", 1))
                finally:
                    ctx.close()

    def test_multiple_items_from_catalogue(self):
        with mobile_server() as url, sync_playwright() as pw:
            with pw.chromium.launch(executable_path=os.getenv("CHROME") or pw.chromium.executable_path) as browser:
                for pickup, width in ((False, 320), (True, 390)):
                    with self.subTest(pickup=pickup):
                        ctx, page = open_mobile(browser, url)
                        try:
                            page.set_default_timeout(10000)
                            page.set_viewport_size({"width": width, "height": 700})
                            dates = seed(page, {}, registered=False)
                            if pickup:
                                work = work_list(dates["today"], os.urandom(32), "multi-item-qa", 38)
                                page.evaluate("async x => (await import('./store.js')).putSecure('guestList', x)", work)
                                route(page, "#/guest-list")
                                page.get_by_role("button", name="1번 수거 결과 기록").click()
                                page.get_by_role("button", name="현장 품목 추가", exact=True).click()
                            else:
                                route(page, "#/guest-list/intake")
                                for label, value in (("신청인", "가상 접수"), ("연락처", "01000009999"),
                                                     ("배출 주소", "가상길 1")):
                                    page.get_by_label(label, exact=True).fill(value)
                            ctx.set_offline(True)
                            page.evaluate("import('./core.js').then(c => c.setTextSize('xl'))")
                            quick = page.get_by_role("group", name="자주 찾는 품목", exact=True)
                            expect(quick.get_by_role("button", name="소파", exact=True)).to_be_visible()
                            basket = page.get_by_role("group", name="담은 품목", exact=True)
                            cards = basket.locator("fieldset")
                            bulk = page.get_by_role("button", name="여러 품목 담기", exact=True)
                            bulk.click()
                            dialog = page.get_by_role("dialog", name="여러 품목 담기", exact=True)
                            dialog.get_by_role("button", name="소파", exact=True).click()
                            sofa = dialog.get_by_role("button", name=re.compile("3인용 소파"))
                            sofa.scroll_into_view_if_needed()
                            self.assertTrue(sofa.evaluate("""e => {
                                const b = e.getBoundingClientRect();
                                return b.height >= 44 && e.contains(document.elementFromPoint(b.x+b.width/2, b.y+b.height/2));
                            }"""), "하단 담기 버튼이 규격 선택 영역을 가립니다.")
                            sofa.click()
                            dialog.get_by_role("searchbox", name="품목 검색").fill("식탁")
                            dialog.get_by_role("button", name=re.compile("6인용 이상.*대리석.*단가 확인 대기")).click()
                            expect(dialog.locator("details > summary")).to_contain_text("확정 소계 10,000원 · 단가 확인 대기 1종")
                            expect(dialog.get_by_label("품목 분류", exact=True)).to_be_visible()
                            dialog.get_by_label("품목 분류", exact=True).select_option(label="가구")
                            expect(dialog.get_by_role("searchbox", name="품목 검색")).to_have_value("")
                            expect(dialog.get_by_role("button", name="선택한 2개 담기")).to_be_enabled()
                            dialog.get_by_role("button", name="취소", exact=True).click()
                            expect(cards).to_have_count(1)
                            expect(page.get_by_label("품목명", exact=True)).to_have_value("")
                            quick.get_by_role("button", name="의자", exact=True).click()
                            cards.first.get_by_role("button", name=re.compile("고정식 의자")).click()
                            expect(cards.first.get_by_label("품목 수량", exact=True)).to_be_focused()
                            expect(cards.first.locator(".guest-item-summary")).to_contain_text("2,000원")
                            cards.first.get_by_label("품목명", exact=True).fill("")
                            bulk.click()
                            dialog.get_by_role("button", name="소파", exact=True).click()
                            dialog.get_by_role("button", name=re.compile("3인용 소파")).click()
                            dialog.get_by_label("품목 분류", exact=True).select_option(label="생활용품")
                            dialog.get_by_role("button", name="의자", exact=True).click()
                            chair_spec = dialog.get_by_role("button", name=re.compile("고정식 의자"))
                            chair_spec.click()
                            expect(chair_spec).to_have_attribute("aria-pressed", "true")
                            chair_spec.click()
                            expect(chair_spec).to_have_attribute("aria-pressed", "false")
                            chair_spec.click()
                            dialog.get_by_role("searchbox", name="품목 검색", exact=True).fill("ㅈㄹ")
                            dialog.get_by_role("button", name=re.compile("120cm 이상")).click()
                            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                            dialog.get_by_role("button", name="선택한 3개 담기", exact=True).click()
                            expect(cards).to_have_count(3)
                            self.assertTrue(basket.evaluate("""el => !!(el.parentElement.querySelector('.guest-item-total')
                                .compareDocumentPosition(el) & Node.DOCUMENT_POSITION_FOLLOWING)"""),
                                "담은 목록의 금액을 확인하려고 전체 행을 지나쳐야 합니다.")
                            heads = cards.locator(".guest-item-summary")
                            expect(heads.nth(0)).to_contain_text("3인용 소파")
                            expect(heads.nth(1)).to_contain_text("고정식 의자")
                            expect(heads.nth(2)).to_contain_text("1쪽")
                            heads.nth(1).click()
                            qty = cards.nth(1).get_by_label("품목 수량", exact=True)
                            qty.fill("3")
                            expect(heads.nth(1)).to_contain_text("6,000원")
                            if pickup:
                                cards.nth(1).get_by_label("추가 품목 수거 수량", exact=True).fill("2")
                                page.get_by_label("변동·미수거 사유", exact=True).fill("가상 추가")
                            heads.first.click()
                            cards.first.get_by_role("button", name="품목 삭제", exact=True).click()
                            expect(cards).to_have_count(2)
                            expect(heads.first).to_contain_text("6,000원")
                            bulk.click()
                            dialog.get_by_role("button", name="의자", exact=True).click()
                            expect(dialog.get_by_role("button", name=re.compile("고정식 의자"))).to_be_disabled()
                            expect(dialog.get_by_role("button", name=re.compile("회전식 의자"))).to_be_enabled()
                            dialog.get_by_role("button", name="취소", exact=True).click()
                            back = "배차로 돌아가기" if pickup else "현장 기록으로 돌아가기"
                            page.get_by_role("button", name=back, exact=True).click()
                            if pickup:
                                page.get_by_role("button", name="1번 수거 결과 이어쓰기", exact=True).click()
                            else:
                                route(page, "#/guest-list/intake")
                            expect(heads.first).to_contain_text("3개")
                            expect(heads.nth(1)).to_contain_text("1쪽")
                            heads.nth(1).click()
                            invalid = cards.nth(1).get_by_label("품목 수량", exact=True)
                            invalid.fill("0")
                            heads.first.click()
                            submit = page.get_by_role("button", name="수거 결과 저장" if pickup else "현장 접수 저장", exact=True)
                            submit.click()
                            expect(invalid).to_be_focused()
                            invalid.fill("1")
                            submit.click()
                            expect(submit).to_have_count(0)
                            groups = page.evaluate("import('./store.js').then(s=>s.getSecure('guestWorkJournal'))")
                            items = next(e for g in groups for e in g["entries"])["additions" if pickup else "items"]
                            self.assertEqual([(i["name"], i["qty"]) for i in items], [("의자", 3), ("장롱", 1)])
                            if pickup:
                                self.assertEqual([i["collected"] for i in items], [2, 1])
                        finally:
                            ctx.close()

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
