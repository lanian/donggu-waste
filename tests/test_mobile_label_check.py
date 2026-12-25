"""휴대폰 '실물 배출표를 확인했습니다' 표시: 화면을 다시 그려도 남고, 결과를 저장한 뒤에 눌러도 기록된다.

실행: python tests/test_mobile_label_check.py (CHROME=Chromium 실행 파일)
예전에는 사진을 찍는 등 화면이 다시 그려지면 표시가 말없이 풀렸고, 저장 뒤에 누른 표시는 버려져 PC 마감이 보류됐다.
실제 PIN·암호화 IndexedDB를 쓰고, 자료는 모두 가상 자료다.
"""
from __future__ import annotations

import datetime as dt
import json
import random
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


def close_text(page):
    route(page, "#/export")
    return page.locator(".close-check").inner_text()


def close_check_lists_what_pc_will_hold(browser, url):
    print("\n— 결과 보내기의 마감 점검: 배출표 확인을 빠뜨린 곳 —")
    ctx, page, check, done = open_stop(browser, url)
    try:
        page.evaluate("""async () => { const S = await import('./store.js');
            await S.putRaw('device', window.__workflowDevice); await S.putRaw('pc', window.__workflowPc); }""")
        done.click()
        expect(page.get_by_text("저장된 결과: 수거 완료", exact=False)).to_be_visible()
        ok(trace_unchecked(page) == 2 and "배출표 확인 안 함 1곳" in close_text(page), "확인 없이 저장한 곳을 알려 준다(PC도 보류)")
        if page.locator(".close-check").get_attribute("open") is None:  # 17시가 지나면 처음부터 펼쳐져 있다
            page.locator(".close-check summary").click()
        page.get_by_role("button", name="1번 배출표 확인하러 가기", exact=True).click()
        check.click()
        expect(check).to_be_disabled()
        ok(trace_unchecked(page) == 0 and "배출표" not in close_text(page), "가서 확인하면 사라진다(PC도 풀림)")
        # 확인한 뒤 1개를 내려놓고 결과만 다시 저장: 마지막 기록에는 확인이 없지만 PC는 이미 확인된 것으로 본다
        route(page, "#/stop/workflow-1")
        page.get_by_role("button", name="가상 의자 실은 수량 빼기", exact=True).click()
        page.wait_for_function("async () => (await import('./core.js')).st.events.at(-1).kind === 'ITEM_RESULT'")
        page.evaluate("async () => { await (await import('./core.js')).saving; }")
        redraw(page)
        page.get_by_role("button", name="일부 수거", exact=True).click()
        page.get_by_role("dialog").locator(".reason-chip").first.click()
        page.get_by_role("dialog").get_by_role("button", name="이 사유로 일부 수거 저장", exact=True).click()
        expect(page.get_by_text("저장된 결과: 일부 수거", exact=False)).to_be_visible()
        ok("labels_checked" not in attempts(page)[-1] and trace_unchecked(page) == 0 and "배출표" not in close_text(page),
           "확인한 뒤 수량만 줄여 다시 저장한 곳은 PC가 보류하지 않으므로 '안 함'이라고 하지 않는다")
    finally:
        ctx.close()

    ctx, page, check, done = open_stop(browser, url)
    try:
        page.evaluate("""async () => { const S = await import('./store.js');
            await S.putRaw('device', window.__workflowDevice); await S.putRaw('pc', window.__workflowPc); }""")
        mark(page, "확인")
        done.click()
        expect(page.get_by_text("저장된 결과: 수거 완료", exact=False)).to_be_visible()
        ok(trace_unchecked(page) == 0 and "배출표" not in close_text(page), "품목별 스티커를 모두 확인으로 적은 곳은 PC도 확인으로 보므로 뺀다")
        route(page, "#/stop/workflow-1")
        mark(page, "없음", "그래도 수거")
        text = close_text(page)
        ok(trace_unchecked(page) == 2 and "배출표 없음·불일치 1곳" in text and "확인 안 함" not in text,
           "없음으로 적고 실은 곳은 PC가 보류하지만 '안 함'이 아니라 '없음·불일치'로 알린다")
    finally:
        ctx.close()


def random_visit(rng):
    """품목 두 개, 이틀에 걸친 휴대폰 기록을 앱이 남기는 모양으로 만든다. 첫 품목은 전날 다른 휴대폰이 확인해 실은 1개에서 이어 센다."""
    prior, count, marks, events = {"a": 1, "b": 0}, {"a": 1, "b": 0}, {}, []
    for n in range(rng.randint(3, 14)):
        day = "02" if n < 6 else "03"   # 한국 시각 날짜가 중간에 바뀐다
        line, kind = rng.choice("ab"), rng.choice(["ITEM_RESULT", "ITEM_RESULT", "STICKER_CHECK", "ATTEMPT", "ATTEMPT"])
        body = {"line_id": line}
        if kind == "ITEM_RESULT":
            count[line] = rng.randint(prior[line], 4)
            body.update(qty_confirmed=4, qty_collected=count[line])
        elif kind == "STICKER_CHECK":
            marks[line] = body["result"] = rng.choice(["OK", "MISSING", "MISMATCH"])
        else:
            body = {"outcome": rng.choice(["DONE", "PARTIAL", "ON_HOLD"])}
            checked = rng.random() < 0.5
            if marks or checked:
                body["labels_from"] = {k: prior[k] for k in "ab" if count[k] > prior[k] and marks.get(k, "OK") == "OK"}
            if checked:
                body["labels_checked"] = True
        events.append({"request_id": "r", "event_id": f"e{n}", "gen": "g", "seq": n + 1, "kind": kind, "body": body, "ts": f"2026-03-{day}T14:{n:02d}:00Z"})
    return events


def matches_the_pc_rule(browser, url):
    print("\n— 마감 점검의 판정을 PC 규칙과 대조 —")
    page = browser.new_page()
    try:
        page.goto(url)
        rng = random.Random(82)
        visits = [random_visit(rng) for _ in range(400)]
        item = {"name": "가상 의자", "spec": "", "qty": 4}
        found = page.evaluate("""async ({ visits, items }) => { const { labelsUnchecked } = await import('./fees.js');
            return visits.map((events) => labelsUnchecked({ request_id: 'r', items }, events)); }""",
            {"visits": visits, "items": [{**item, "line_id": "a", "prior_collected": 1}, {**item, "line_id": "b"}]})
        held = []
        for events in visits:
            before = [("ITEM_RESULT", {"line_id": "a", "qty_confirmed": 4, "qty_collected": 1}),
                      ("ATTEMPT", {"outcome": "PARTIAL", "labels_checked": True, "labels_from": {"a": 0}})]
            rows = [{"event_id": f"old{n}", "device_id": "other", "gen": "", "device_seq": n, "kind": kind, "body_json": json.dumps(body),
                     "device_ts": "2026-02-01T01:00:00Z", "imported_at": "2026-02-01T01:00:00Z", "mobile": 1} for n, (kind, body) in enumerate(before)]
            rows += [{"event_id": e["event_id"], "device_id": "phone", "gen": e["gen"], "device_seq": e["seq"], "kind": e["kind"], "body_json": json.dumps(e["body"]),
                      "device_ts": e["ts"], "imported_at": e["ts"], "mobile": 1} for e in events]
            trace = collection.trace_pure([{"line_id": "a", "name": "가상 의자"}, {"line_id": "b", "name": "가상 의자"}], rows)
            held.append(sorted({s["line_id"] for s in trace["segments"] if s.get("unchecked")}))
        wrong = next((n for n in range(len(visits)) if sorted(found[n]) != held[n]), None)
        ok(wrong is None, "PC가 보류하는 품목과 같다" if wrong is None else f"{wrong}번째: 휴대폰 {found[wrong]} / PC {held[wrong]} {visits[wrong]}")
        ok(0 < sum(map(bool, held)) < len(held), f"보류되는 방문과 아닌 방문을 모두 견줬다({sum(map(bool, held))}/{len(held)})")
    finally:
        page.close()


def main():
    with mobile_server() as url, sync_playwright() as pw:
        browser = launch_browser(pw)
        try:
            for case in (c for c in (tick_survives_redraw, quantity_change_needs_a_new_check, check_after_saving_is_recorded, saved_check_does_not_cover_more_items,
                         check_right_after_tapping_the_quantity, check_says_where_this_collection_started, item_marked_ok_after_missing,
                         sticker_ok_without_loading_confirms_nothing_earlier,
                         earlier_load_is_not_confirmed_by_an_empty_visit, nothing_collected_has_nothing_to_check,
                         close_check_lists_what_pc_will_hold, matches_the_pc_rule)
                         if not sys.argv[1:] or c.__name__ in sys.argv[1:]):
                case(browser, url)
        finally:
            browser.close()
    print(f"\n통과 {passed()}개")


if __name__ == "__main__":
    main()
