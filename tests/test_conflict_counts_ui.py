"""충돌함에서 이미 수거한 수량을 바꾸는 반영은 숫자를 보이고 확인받고, 완료된 접수에 빠진 수거분은 [수거 처리]로 더한다."""
import unittest

from playwright.sync_api import expect, sync_playwright

from support.browser import launch_browser
from support.team_results import DAY, NEXT, TeamResults
from test_label_usage_api import UsageHTTPCase
from dgpc import service as S


class ConflictCountUITests(TeamResults, UsageHTTPCase):
    def setUp(self):
        super().setUp()
        self.pw = sync_playwright().start()
        self.browser = launch_browser(self.pw)
        self.context = self.browser.new_context(viewport={"width": 1440, "height": 900}, service_workers="block")
        self.url = f"http://127.0.0.1:{self.port}/"
        self.context.add_cookies([{"name": "dg_s", "value": self.admin_cookie.split("=", 1)[1], "url": self.url}])
        self.page = self.context.new_page()
        self.errors = []
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))

    def tearDown(self):
        try:
            self.context.close()
            self.browser.close()
            self.pw.stop()
        finally:
            super().tearDown()

    def qty(self, r):
        now = S.get_request(self.con, r["id"])
        return now["status"], now["state"]["lines"][0]["qty_collected"]

    def test_replacing_a_count_and_adding_the_missing_pickup(self):
        first_phone, second_phone, lines, stops, listed, _ = self.two_teams(2)
        (part, a), (done, b) = lines
        self.upload(NEXT, second_phone, *self.visit(NEXT, second_phone, listed[0], a, 2, "PARTIAL"), *self.visit(NEXT, second_phone, listed[1], b, 2, "DONE", confirmed=2))
        self.upload(DAY, first_phone, *(x for stop, (_, line) in zip(stops, lines) for x in self.visit(DAY, first_phone, stop, line, 1, "PARTIAL")), stamp=NEXT + "T05:30:00Z")
        page = self.page
        page.goto(self.url + "#/results", wait_until="domcontentloaded")
        group = page.locator("#conflicts tr.grp", has=page.locator(f'a[href="#/request/{part["id"]}"]'))
        row = group.locator("xpath=following-sibling::tr[1]")
        expect(row).to_be_visible(timeout=12000)
        row.get_by_label("판단 사유").fill("가상 다음 팀이 잘못 적음")
        row.get_by_role("button", name="반영", exact=True).click()
        dialog = page.get_by_role("dialog")
        expect(dialog).to_contain_text("이미 수거한 2개를 1개로 바꿀까요?")
        expect(dialog).to_contain_text("PC 수거 처리")
        dialog.get_by_role("button", name="취소", exact=True).click()
        expect(dialog).to_have_count(0)
        self.assertEqual(self.qty(part), ("PARTIAL", 2), "취소하면 그대로 둔다")
        row.get_by_role("button", name="반영", exact=True).click()
        dialog.get_by_role("button", name="1개로 바꾸기", exact=True).click()
        expect(page.locator(".toast", has_text="반영했습니다")).to_be_visible(timeout=8000)
        self.assertEqual(self.qty(part)[1], 1)

        page.goto(self.url + f"#/request/{done['id']}", wait_until="domcontentloaded")
        collect = page.locator(".collection-workspace").get_by_role("button", name="수거 처리", exact=True)
        expect(collect).to_be_enabled(timeout=12000)
        collect.click()
        form = page.get_by_role("region", name="PC 수거 처리", exact=True)
        expect(form).to_contain_text("충돌함에서 기다리는 수거분이 빠진 채 완료된 접수입니다")
        form.get_by_label("실제 수거일", exact=True).fill(DAY)
        form.get_by_label("1번 현장 확인 수량", exact=True).fill("3")
        form.get_by_label("1번 이번 수거 개수", exact=True).fill("1")
        form.get_by_role("checkbox", name="이번 수거 수량만큼 실물 배출표를 확인했습니다").check()
        form.get_by_label("마감 후 수정 사유", exact=True).fill("가상 앞 팀 수거분")
        form.get_by_role("button", name="수거 결과 저장", exact=True).click()
        expect(form).to_have_count(0, timeout=12000)
        self.assertEqual(self.qty(done), ("DONE", 3))
        expect(collect).to_be_disabled(timeout=12000)  # 충돌함의 기록을 아직 거부하지 않았어도 두 번 넣게 열어 두지 않는다

        S.resolve_conflicts_bulk(self.con, "REJECT", "가상 PC에 입력함", request_id=done["id"])
        page.reload(wait_until="domcontentloaded")
        expect(collect).to_be_disabled(timeout=12000)
        self.assertEqual(self.errors, [])

    def test_entry_form_tells_about_a_visit_in_progress(self):
        _, second_phone, [(r, line)], _, listed, _ = self.two_teams()
        self.upload(NEXT, second_phone, self.item(NEXT, second_phone, listed[0], line, 2, 2))
        page = self.page
        page.goto(self.url + f"#/request/{r['id']}", wait_until="domcontentloaded")
        page.locator(".collection-workspace").get_by_role("button", name="수거 처리", exact=True).click(timeout=12000)
        form = page.get_by_role("region", name="PC 수거 처리", exact=True)
        expect(form).to_contain_text("방문을 마치지 않은 휴대폰이 보낸 수량 2개가 있습니다")
        self.assertEqual(self.errors, [])


if __name__ == "__main__":
    unittest.main()
