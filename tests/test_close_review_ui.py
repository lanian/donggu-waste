"""일일 마감 화면: 취소됐는데 수거한 접수, 이전 갱신본에서 반영한 결과, 마감 회차가 옮긴 접수를 보여 준다.

실행: python tests/test_close_review_ui.py (CHROME=Chromium 실행 파일). 임시 PC 서버·임시 암호화 DB·가상 접수만 쓴다.
"""
from playwright.sync_api import expect, sync_playwright
from support.browser import launch_browser
from test_team_result_recovery import DAY, TeamRecoveryTest
from dgpc import server as SV, service as S


def main():
    fixture = TeamRecoveryTest()
    fixture.setUp()
    try:
        with SV.LOCK:
            fixture.receive_collection_stock()
            crew, phone = fixture.team("가상 두 번 받은 팀")
            (kept, _), (gone, line), (late, _) = (fixture.request() for _ in range(3))
            _, stops, _ = fixture.send(DAY, fixture.plan(DAY, crew, kept, gone), phone)
            S.cancel_request(fixture.con, gone["id"], code="RESIDENT")
            collected = [fixture.event(DAY, phone, stops[1], "ITEM_RESULT", {"line_id": line, "qty_confirmed": 3, "qty_collected": 2}, at="00:17"),
                         fixture.event(DAY, phone, stops[1], body={"outcome": "PARTIAL", "labels_checked": True}, at="00:17")]
            missed = fixture.event(DAY, phone, stops[0], body={"outcome": "NOT_COLLECTED"}, at="00:18")
            fixture.send(DAY, fixture.plan(DAY, crew, kept, late, at="00:20"), phone, at="00:25")
            fixture.upload(DAY, phone, *collected, missed)
            for e in collected:
                S.resolve_conflict(fixture.con, e["event_id"], "APPLY", "가상 실제 수거 확인")
        root = f"http://127.0.0.1:{fixture.port}/"
        with sync_playwright() as pw:
            browser = launch_browser(pw)

            def signed_in(cookie):
                ctx = browser.new_context(service_workers="block", viewport={"width": 1440, "height": 900})
                ctx.route("**/*", lambda route: route.continue_() if route.request.url.startswith(root) else route.abort())
                name, value = cookie.split("=", 1)
                ctx.add_cookies([{"name": name, "value": value, "url": root}])
                page = ctx.new_page()
                page.goto(root + "#/close?date=" + DAY, wait_until="domcontentloaded")
                return page

            page = signed_in(fixture.admin_cookie)
            card = page.locator(".card").filter(has=page.get_by_role("heading", name="취소된 접수의 수거 기록 1건"))
            expect(card).to_contain_text(gone["receipt_no"])
            expect(card).to_contain_text("수거 2개")
            expect(card).to_contain_text("납부 0원")
            expect(card.get_by_role("link")).to_have_attribute("href", f"#/request/{gone['id']}")
            print("  취소된 접수의 수거 기록이 마감 점검에 보임")
            expect(page.get_by_role("region", name="팀별 결과 회수")).to_contain_text("현장 반영 0건 · 이전 갱신본에서 반영 1건 · 미회수 1건")
            print("  이전 갱신본 결과는 따로 세고 미회수에서 뺌")

            with SV.LOCK:
                S.close_day(fixture.con, DAY)
                S.create_user(fixture.con, "review_lead", "가상 팀장", "LEAD", "team-fixture-password-123")
            page = signed_in(fixture.login("review_lead", "team-fixture-password-123"))
            carried = page.locator("details").filter(has_text="1회차에서 이월한 접수")
            expect(carried).to_have_attribute("open", "")
            expect(carried).to_contain_text("2건")
            for r in (kept, late):
                expect(carried.get_by_role("row").filter(has_text=r["receipt_no"])).to_be_visible()
            expect(page.get_by_role("button", name="팀장 확인", exact=True)).to_be_visible()
            print("  팀장이 확인 전에 그 회차가 옮긴 접수를 볼 수 있음")
            browser.close()
    finally:
        fixture.tearDown()


if __name__ == "__main__":
    main()
