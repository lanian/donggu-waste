"""휴대폰 '실물 배출표를 확인했습니다' 표시: 화면을 다시 그려도 남고, 결과를 저장한 뒤에 눌러도 기록된다.

실행: python tests/test_mobile_label_check.py (CHROME=Chromium 실행 파일)
예전에는 사진을 찍는 등 화면이 다시 그려지면 표시가 말없이 풀렸고, 저장 뒤에 누른 표시는 버려져 PC 마감이 보류됐다.
실제 PIN·암호화 IndexedDB를 쓰고, 자료는 모두 가상 자료다.
"""
from __future__ import annotations

import datetime as dt
import json
import sys

from playwright.sync_api import expect, sync_playwright

from support.browser import launch_browser
from support.checks import ok, passed
from support.mobile import daylist, open_mobile, route, seed, stop
from support.servers import mobile_server, unlock
from dgpc import collection  # noqa: E402  (support.mobile이 pc 폴더를 import 경로에 넣는다)

LABEL = "이번 수거 수량만큼 실물 배출표를 확인했습니다"


def attempts(page):
    return page.evaluate("""async () => (await (await import('./store.js')).getSecure('state')).events
        .filter(e => e.kind === 'ATTEMPT').map(({ body: { worker, labels_from, ...body } }) => body)""")


def redraw(page):
    """사진 저장이 끝났을 때처럼 같은 화면을 다시 그린다."""
    page.evaluate("async () => (await import('./core.js')).render()")


def open_stop(browser, url, qty=2, prior=0):
    ctx, page = open_mobile(browser, url)
    today = page.evaluate("async () => (await import('./core.js')).todayKST()")
    first = stop(1, today)
    first["items"][0].update(qty=qty, amount=1000 * qty, prior_collected=prior)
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


def trace_unchecked(page, earlier=(), overnight=False):
    """저장된 기록을 실제 PC 규칙(collection.trace_pure)으로 읽었을 때 실물 확인이 빠진 개수. earlier=전날 이 휴대폰이 보낸 기록(종류, 내용).
    overnight=마지막 결과만 자정을 넘겨 저장한 것으로 본다."""
    events = page.evaluate("""async () => (await (await import('./store.js')).getSecure('state')).events""")
    items = [{"line_id": "line-1", "name": "가상 의자", "unit_price": 1000, "price_status": "CONFIRMED"}]
    if overnight:
        before = (dt.datetime.fromisoformat(events[-1]["ts"].replace("Z", "+00:00")) - dt.timedelta(days=1)).isoformat()
        events = [{**e, "ts": before} for e in events[:-1]] + events[-1:]
    events = [{**events[0], "event_id": f"earlier-{n}", "seq": n - len(earlier), "kind": kind, "body": body, "ts": "2026-01-01T01:00:00Z"}
              for n, (kind, body) in enumerate(earlier)] + events
    trace = collection.trace_pure(items, [{"event_id": e["event_id"], "device_id": "phone", "gen": e["gen"], "device_seq": e["seq"], "kind": e["kind"],
        "body_json": json.dumps(e["body"]), "device_ts": e["ts"], "imported_at": e["ts"], "mobile": 1, "assign_ver": e["assign_ver"]} for e in events])
    return sum(s["qty"] for s in trace["segments"] if s.get("unchecked"))


def saved_check_does_not_cover_more_items(browser, url):
    print("\n— 1개를 확인해 저장한 뒤 나머지를 더 실음 —")
    ctx, page, check, done = open_stop(browser, url)
    try:
        page.get_by_role("button", name="가상 의자 실은 수량 더하기", exact=True).click()
        page.wait_for_function("async () => (await import('./core.js')).st.events.some(e => e.kind === 'ITEM_RESULT')")
        redraw(page)
        check.check()
        page.get_by_role("button", name="일부 수거", exact=True).click()
        page.get_by_role("dialog").locator(".reason-chip").first.click()
        page.get_by_role("dialog").get_by_role("button", name="이 사유로 일부 수거 저장", exact=True).click()
        expect(page.get_by_text("저장된 결과: 일부 수거", exact=False)).to_be_visible()
        expect(check).to_be_checked()
        ok(trace_unchecked(page) == 0, "1개는 확인됨")
        done.click()
        page.get_by_role("dialog").get_by_role("button", name="수량 채우고 완료", exact=True).click()
        expect(page.get_by_text("저장된 결과: 수거 완료", exact=False)).to_be_visible()
        ok("labels_checked" not in attempts(page)[-1], "앞 확인이 새로 실은 1개까지 따라가지 않는다")
        ok(trace_unchecked(page) == 1, "PC는 더 실은 1개만 확인 대기로 본다")
        expect(check).not_to_be_checked()
        expect(page.get_by_text("수량이 바뀌어 배출표 확인 표시를 풀었습니다", exact=False)).to_be_visible()
        check.click()
        expect(check).to_be_disabled()
        expect(check).to_be_checked()
        ok(trace_unchecked(page) == 0, "다시 확인하면 모두 풀린다")
    finally:
        ctx.close()


def check_right_after_tapping_the_quantity(browser, url):
    print("\n— 수량을 누른 직후(저장 전) 표시 —")
    ctx, page, check, done = open_stop(browser, url)
    try:
        plus = page.get_by_role("button", name="가상 의자 실은 수량 더하기", exact=True)
        plus.click()
        check.click()
        page.wait_for_function("async () => (await import('./core.js')).st.events.some(e => e.kind === 'ITEM_RESULT')")
        redraw(page)
        expect(check).to_be_checked()
        ok(True, "바꾼 수량을 보고 누른 표시는 풀리지 않는다")
        # 표시한 뒤 수량을 더 누르고 곧바로 저장: 늘어난 수량은 확인한 것이 아니다
        page.evaluate("""() => { document.querySelector('[aria-label="가상 의자 실은 수량 더하기"]').click();
            [...document.querySelectorAll('button')].find(b => b.textContent === '전부 실음 · 수거 완료').click(); }""")
        expect(page.get_by_text("저장된 결과: 수거 완료", exact=False)).to_be_visible()
        ok(attempts(page) == [{"outcome": "DONE"}], "표시한 뒤 늘린 수량에는 확인을 붙이지 않는다")
    finally:
        ctx.close()


def check_says_where_this_collection_started(browser, url):
    print("\n— 이전 수거분이 있는 방문의 확인 범위 —")
    ctx, page, check, done = open_stop(browser, url, qty=3, prior=2)
    try:
        done.click()
        expect(page.get_by_text("저장된 결과: 수거 완료", exact=False)).to_be_visible()
        check.click()
        expect(check).to_be_disabled()
        bodies = page.evaluate("""async () => (await (await import('./store.js')).getSecure('state')).events
            .filter(e => e.kind === 'ATTEMPT').map(e => [e.body.labels_checked || false, e.body.labels_from || null])""")
        ok(bodies == [[False, None], [True, {"line-1": 2}]], "이전 2개 다음부터 확인했다고 PC에 알린다")
    finally:
        ctx.close()


def mark(page, name, then=None):
    """품목별 스티커 확인을 누르고 저장될 때까지 기다린다."""
    options = page.locator("#st-result .sticker-options")
    if options.get_attribute("open") is None:
        options.locator("summary").click()
    page.get_by_role("group", name="가상 의자 스티커·신고필증", exact=True).get_by_role("button", name=name, exact=True).click()
    if then:
        page.get_by_role("dialog").get_by_role("button", name=then, exact=True).click()
    page.wait_for_function("""async result => (await import('./core.js')).st.events.filter(e => e.kind === 'STICKER_CHECK').at(-1)?.body.result === result""",
                           arg="OK" if name == "확인" else "MISSING")
    page.evaluate("async () => { await (await import('./core.js')).saving; }")


def sticker_ok_without_loading_confirms_nothing_earlier(browser, url):
    print("\n— 싣지 않고 스티커만 확인으로 적은 재방문 —")
    ctx, page, _, _ = open_stop(browser, url, qty=3, prior=1)
    try:
        mark(page, "확인")
        page.get_by_role("button", name="보류", exact=True).click()
        page.get_by_role("button", name="보류로 저장", exact=True).click()
        expect(page.get_by_text("저장된 결과: 보류", exact=False)).to_be_visible()
        # 전날 1개를 수량만 적고 결과는 저장하지 않았다: 오늘 결과와 함께 확정되지만 오늘 확인한 것은 아니다
        ok(trace_unchecked(page, [("ITEM_RESULT", {"line_id": "line-1", "qty_confirmed": 3, "qty_collected": 1})]) == 1,
           "오늘 싣지 않았으면 전날 저장하지 않은 1개까지 확인된 것으로 보내지 않는다")
    finally:
        ctx.close()


def item_marked_ok_after_missing(browser, url):
    print("\n— 스티커 없음으로 적은 품목 —")
    ctx, page, check, done = open_stop(browser, url)
    try:
        mark(page, "없음", "그래도 수거")
        check.check()
        done.click()
        expect(page.get_by_text("저장된 결과: 수거 완료", exact=False)).to_be_visible()
        ok(trace_unchecked(page) == 2, "전체 확인을 표시해도 없음으로 적은 품목은 PC에서 보류")
        ok(trace_unchecked(page, overnight=True) == 2, "없음으로 적고 자정을 넘겨 저장해도 보류")
        mark(page, "확인")
        page.get_by_role("button", name="수거 완료", exact=False).first.click()
        page.wait_for_function("async () => (await import('./core.js')).st.events.filter(e => e.kind === 'ATTEMPT').length === 2")
        page.evaluate("async () => { await (await import('./core.js')).saving; }")
        ok(trace_unchecked(page) == 0, "그 품목을 확인으로 바꾸고 결과를 다시 저장하면 풀린다")
    finally:
        ctx.close()


def earlier_load_is_not_confirmed_by_an_empty_visit(browser, url):
    print("\n— 이번에 실은 것이 없는 재방문 —")
    ctx, page, check, _ = open_stop(browser, url, prior=1)
    try:
        check.check()
        page.get_by_role("button", name="보류", exact=True).click()
        page.get_by_role("button", name="보류로 저장", exact=True).click()
        expect(page.get_by_text("저장된 결과: 보류", exact=False)).to_be_visible()
        ok(attempts(page) == [{"outcome": "ON_HOLD"}], "앞서 실은 것까지 확인했다고 보내지 않는다")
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
            for case in (c for c in (tick_survives_redraw, quantity_change_needs_a_new_check, check_after_saving_is_recorded, saved_check_does_not_cover_more_items,
                         check_right_after_tapping_the_quantity, check_says_where_this_collection_started, item_marked_ok_after_missing,
                         sticker_ok_without_loading_confirms_nothing_earlier,
                         earlier_load_is_not_confirmed_by_an_empty_visit, nothing_collected_has_nothing_to_check)
                         if not sys.argv[1:] or c.__name__ in sys.argv[1:]):
                case(browser, url)
        finally:
            browser.close()
    print(f"\n통과 {passed()}개")


if __name__ == "__main__":
    main()
