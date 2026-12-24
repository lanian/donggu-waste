"""휴대폰 '실물 배출표를 확인했습니다' 표시: 화면을 다시 그려도 남고, 결과를 저장한 뒤에 눌러도 기록된다.

실행: python tests/test_mobile_label_check.py (CHROME=Chromium 실행 파일)
예전에는 사진을 찍는 등 화면이 다시 그려지면 표시가 말없이 풀렸고, 저장 뒤에 누른 표시는 버려져 PC 마감이 보류됐다.
실제 PIN·암호화 IndexedDB를 쓰고, 자료는 모두 가상 자료다.
"""
from __future__ import annotations

from playwright.sync_api import expect, sync_playwright

from support.browser import launch_browser
from support.checks import ok, passed
from support.mobile import daylist, open_mobile, route, seed, stop
from support.servers import mobile_server, unlock

LABEL = "이번 수거 수량만큼 실물 배출표를 확인했습니다"


def attempts(page):
    return page.evaluate("""async () => (await (await import('./store.js')).getSecure('state')).events
        .filter(e => e.kind === 'ATTEMPT').map(({ body: { worker, ...body } }) => body)""")


def redraw(page):
    """사진 저장이 끝났을 때처럼 같은 화면을 다시 그린다."""
    page.evaluate("async () => (await import('./core.js')).render()")


def open_stop(browser, url, qty=2):
    ctx, page = open_mobile(browser, url)
    today = page.evaluate("async () => (await import('./core.js')).todayKST()")
    first = stop(1, today)
    first["items"][0].update(qty=qty, amount=1000 * qty)
    seed(page, {"daylist": daylist(today, [first, stop(2, today)])}, registered=False)
    route(page, "#/stop/workflow-1")
    return ctx, page, page.get_by_role("checkbox", name=LABEL), page.get_by_role("button", name="전부 실음 · 수거 완료", exact=True)


def tick_survives_redraw(browser, url):
    print("\n— 저장 전 표시 —")
    ctx, page, check, done = open_stop(browser, url)
    try:
        check.check()
        redraw(page)
        expect(check).to_be_checked()
        ok(True, "화면을 다시 그려도(사진 저장 등) 표시가 남는다")
        route(page, "#/stop/workflow-2")
        expect(check).not_to_be_checked()
        ok(True, "다른 방문에는 옮겨 가지 않는다")
        route(page, "#/stop/workflow-1")
        expect(check).to_be_checked()
        done.click()
        expect(page.get_by_text("저장된 결과: 수거 완료", exact=False)).to_be_visible()
        ok(attempts(page) == [{"outcome": "DONE", "labels_checked": True}], "결과와 함께 확인이 저장된다")
        expect(check).to_be_checked()
        expect(check).to_be_disabled()
        page.reload()
        unlock(page)
        route(page, "#/stop/workflow-1")
        expect(check).to_be_checked()
        ok(True, "앱을 다시 열어도 확인이 기록된 것을 볼 수 있다")
    finally:
        ctx.close()


def quantity_change_needs_a_new_check(browser, url):
    print("\n— 표시한 뒤 수량을 바꾼 경우 —")
    ctx, page, check, _ = open_stop(browser, url)
    try:
        check.check()
        page.get_by_role("button", name="가상 의자 실은 수량 더하기", exact=True).click()
        page.wait_for_function("async () => (await import('./core.js')).st.events.some(e => e.kind === 'ITEM_RESULT')")
        redraw(page)
        expect(check).not_to_be_checked()
        expect(page.get_by_text("수량이 바뀌어 배출표 확인 표시를 풀었습니다", exact=False)).to_be_visible()
        ok(True, "바뀐 수량은 다시 확인해야 하고, 표시가 풀린 까닭을 알려 준다")
    finally:
        ctx.close()


def check_after_saving_is_recorded(browser, url):
    print("\n— 결과를 저장한 뒤 표시 —")
    ctx, page, check, done = open_stop(browser, url)
    try:
        done.click()
        expect(page.get_by_text("저장된 결과: 수거 완료", exact=False)).to_be_visible()
        expect(check).to_be_enabled()
        expect(check).not_to_be_checked()
        check.click()
        expect(check).to_be_checked()
        expect(check).to_be_disabled()
        ok(attempts(page) == [{"outcome": "DONE"}, {"outcome": "DONE", "labels_checked": True}],
           "저장한 결과는 지우지 않고, 같은 결과에 확인을 더해 다시 저장한다")
    finally:
        ctx.close()


def nothing_collected_has_nothing_to_check(browser, url):
    print("\n— 실은 것이 없는 결과 —")
    ctx, page, check, _ = open_stop(browser, url)
    try:
        page.get_by_role("button", name="보류", exact=True).click()
        page.get_by_role("button", name="보류로 저장", exact=True).click()
        expect(page.get_by_text("저장된 결과: 보류", exact=False)).to_be_visible()
        expect(check).to_be_disabled()
        ok(attempts(page) == [{"outcome": "ON_HOLD"}], "보류·미수거에는 확인할 배출표가 없어 표시를 받지 않는다")
    finally:
        ctx.close()


def main():
    with mobile_server() as url, sync_playwright() as pw:
        browser = launch_browser(pw)
        try:
            for case in (tick_survives_redraw, quantity_change_needs_a_new_check, check_after_saving_is_recorded, nothing_collected_has_nothing_to_check):
                case(browser, url)
        finally:
            browser.close()
    print(f"\n통과 {passed()}개")


if __name__ == "__main__":
    main()
