"""휴대폰: 저장하지 못한 사진을 스스로 버리지 않는다.

찍은 사진은 암호화 저장이 끝나기 전까지 메모리에만 있다. 예전에는 저장이 3번 실패하면(간격 없이 연달아) 대기열에서 빼 버려
증거 사진을 잃었다.

- 저장 오류: 사진을 대기열에 두고 간격을 두어 다시 저장한다. 연달아 불러도 시도 횟수를 헛되이 쓰지 않는다.
- 막힌 사진이 뒤에 찍은 사진의 저장을 막지 않는다.
- 다시 저장을 기다리는 동안에도 잠금은 바로 된다(기다림이 저장 흐름 안에 있으면 잠금이 그만큼 늦어진다).
- 그림 파일을 끝내 읽지 못한 사진·붙일 접수가 없는 사진만 원본을 놓고, 다시 찍기 안내를 암호화 상태에 남긴다.
  안내는 앱을 다시 열어도 보이고, 같은 접수·단계의 사진을 저장하거나 사람이 지우면 사라진다.

실행: python tests/test_mobile_photo_retry.py [시험 이름 ...] (CHROME=Chromium 실행 파일, 이름 없으면 전부)
실제 PIN·암호화 IndexedDB를 쓰고, 자료는 모두 가상 자료다.
"""
from __future__ import annotations

import os
import sys

from playwright.sync_api import expect, sync_playwright

from test_mobile_result_release import disk_state, memory_state, route
from support.servers import mobile_server, unlock
from test_workflow_mobile import daylist, open_mobile, seed, stop

STOP = "workflow-1"
WAITING = "지우지 않고 대기 중"
passed = 0


def ok(condition, message):
    global passed
    if not condition:
        raise AssertionError("실패: " + message)
    passed += 1
    print("  ✓", message, flush=True)


def start(browser, url, stops=1):
    ctx, page = open_mobile(browser, url)
    today = page.evaluate("async () => (await import('./core.js')).todayKST()")
    seed(page, {"daylist": daylist(today, [stop(n, today) for n in range(1, stops + 1)])})
    route(page, f"#/stop/{STOP}")
    return ctx, page


def add_photo(page, photo_id, *, stop_id=STOP, phase="BEFORE", readable=True):
    """카메라에서 돌아온 직후처럼 대기열에 사진 한 장을 넣는다(저장은 아직 시작하지 않음)."""
    page.evaluate("""async ({ stopId, phase, photoId, readable }) => {
        const C = await import('./core.js');
        let body = ['가상 자료: 그림이 아님'];
        if (readable) {
            const canvas = document.createElement('canvas');
            canvas.width = canvas.height = 8;
            canvas.getContext('2d').fillRect(0, 0, 8, 8);
            body = [await new Promise((resolve) => canvas.toBlob(resolve, 'image/jpeg', 0.8))];
        }
        C.pendingPhotos.push({ stopId, phase, lineId: null, photoId, file: new File(body, '가상.jpg', { type: 'image/jpeg' }),
            at: new Date().toISOString(), fileTs: null, geo: null });
    }""", {"stopId": stop_id, "phase": phase, "photoId": photo_id, "readable": readable})


def flush(page, *, force=False, times=1):
    for _ in range(times):
        page.evaluate("async force => { await (await import('./core.js')).flushPhotos(force); }", force)


def pending(page):
    return page.evaluate("""async () => (await import('./core.js')).pendingPhotos.map((p) => (
        { id: p.photoId || null, fails: p.fails || 0, waitMs: p.retryAt ? p.retryAt - Date.now() : 0 }))""")


def wait_queue_empty(page, timeout):
    """대기열이 빌 때까지 기다린다. 기다리는 조건은 약속(Promise)이 아닌 값이어야 해서 모듈을 먼저 꺼내 둔다."""
    page.evaluate("async () => { window.__photoCore = await import('./core.js'); }")
    page.wait_for_function("() => window.__photoCore.pendingPhotos.length === 0", timeout=timeout)


def break_photo_store(page, needle=""):
    """사진 암호문 쓰기만 실패시킨다(저장 공간 부족이 아닌 일시 오류). needle 이 있으면 그 사진만."""
    page.evaluate("""needle => { window.__photoPut = window.__photoPut || IDBObjectStore.prototype.put;
        IDBObjectStore.prototype.put = function (value, key) {
            if (typeof key === 'string' && key.startsWith('b:ph:') && key.includes(needle)) throw new DOMException('synthetic photo write', 'UnknownError');
            return window.__photoPut.apply(this, arguments); }; }""", needle)


def restore_photo_store(page):
    page.evaluate("() => { IDBObjectStore.prototype.put = window.__photoPut; }")


def saved_photos(page):
    """암호화 저장소에 사진 암호문과 기록이 모두 있는 사진 ID."""
    return page.evaluate("""async () => {
        const C = await import('./core.js'), S = await import('./store.js');
        const keys = new Set((await S.keysRaw()).filter((k) => typeof k === 'string' && k.startsWith('b:ph:')).map((k) => k.slice(5)));
        const stored = (await S.getSecure('state')).events.filter((e) => e.kind === 'PHOTO_META').map((e) => e.body.photo_id);
        return stored.filter((id) => keys.has(id)).sort();
    }""")


def retakes(state):
    return [(r["stopId"], r["phase"], r["why"]) for r in state.get("photoRetakes") or []]


def store_failure_keeps_photo(browser, url):
    print("\n— 저장 오류: 사진을 버리지 않고 간격을 두어 다시 저장 —")
    ctx, page = start(browser, url)
    try:
        break_photo_store(page)
        add_photo(page, "photo-a")
        flush(page, times=5)  # 잠금 해제·새 사진·화면 단추가 겹쳐 연달아 불리는 경우
        left = pending(page)
        ok(len(left) == 1 and left[0]["id"] == "photo-a", "저장이 실패해도 사진이 대기열에 남음(예전에는 3번 실패로 버림)")
        ok(left[0]["fails"] == 1 and 0 < left[0]["waitMs"] <= 2000, f"연달아 불러도 한 번만 시도하고 2초 뒤로 예약 ({left[0]})")
        expect(page.locator(".toast.bad")).to_contain_text(WAITING)
        box = page.locator(".pending-photo")
        expect(box).to_contain_text("사진 1장을 아직 저장하지 못했습니다")
        expect(box.get_by_role("button", name="사진 다시 저장", exact=True)).to_be_visible()
        ok(saved_photos(page) == [], "저장되지 않은 사진을 저장됐다고 기록하지 않음")

        restore_photo_store(page)
        wait_queue_empty(page, 8000)
        ok(saved_photos(page) == ["photo-a"], "저장소가 돌아오면 누르지 않아도 예약된 때에 다시 저장됨")
        expect(page.get_by_role("heading", name="사진 1장", exact=True)).to_be_visible()
        expect(page.locator(".pending-photo")).to_have_count(0)
        ok(retakes(memory_state(page)) == [], "저장된 사진에는 다시 찍기 안내를 남기지 않음")
    finally:
        ctx.close()


def manual_retry_ignores_wait(browser, url):
    print("\n— [사진 다시 저장]: 기다리는 간격과 관계없이 바로 다시 저장 —")
    ctx, page = start(browser, url)
    try:
        break_photo_store(page)
        add_photo(page, "photo-a")
        flush(page)
        page.evaluate("async () => { (await import('./core.js')).pendingPhotos[0].retryAt = Date.now() + 600000; }")
        restore_photo_store(page)
        flush(page)
        ok(len(pending(page)) == 1, "자동 저장은 예약된 때까지 기다림")
        page.locator(".pending-photo").get_by_role("button", name="사진 다시 저장", exact=True).click()
        wait_queue_empty(page, 5000)
        ok(saved_photos(page) == ["photo-a"], "사람이 누르면 바로 저장됨")
    finally:
        ctx.close()


def stuck_photo_does_not_block_later(browser, url):
    print("\n— 막힌 사진이 뒤에 찍은 사진을 막지 않음 —")
    ctx, page = start(browser, url)
    try:
        break_photo_store(page, "photo-a")
        add_photo(page, "photo-a")
        add_photo(page, "photo-b", phase="AFTER")
        flush(page)
        ok([p["id"] for p in pending(page)] == ["photo-a"], "막힌 사진만 대기열에 남음")
        ok(saved_photos(page) == ["photo-b"], "뒤에 찍은 사진은 먼저 저장됨")
        restore_photo_store(page)
        flush(page, force=True)
        ok(saved_photos(page) == ["photo-a", "photo-b"] and pending(page) == [], "막혔던 사진도 나중에 저장됨(두 장 모두 보존)")
    finally:
        ctx.close()


def lock_does_not_wait_for_retry(browser, url):
    print("\n— 다시 저장을 기다리는 동안에도 잠금은 바로 됨 —")
    ctx, page = start(browser, url)
    try:
        break_photo_store(page)
        add_photo(page, "photo-a")
        flush(page)
        page.evaluate("async () => { (await import('./core.js')).pendingPhotos[0].retryAt = Date.now() + 5000; }")
        took = page.evaluate("async () => { const C = await import('./core.js'), t = performance.now(); await C.lockNow(); return performance.now() - t; }")
        ok(took < 1500, f"잠금이 재시도 간격만큼 늦어지지 않음 ({took:.0f}ms)")
        expect(page.locator(".pending-photo")).to_contain_text("사진 1장 저장 대기")
        ok(len(pending(page)) == 1, "잠겨도 사진은 메모리 대기열에 남음")
        restore_photo_store(page)
        unlock(page)
        wait_queue_empty(page, 10000)
        ok(saved_photos(page) == ["photo-a"], "잠금 해제 뒤 예약된 때에 저장됨")
    finally:
        ctx.close()


def unreadable_photo_asks_retake(browser, url):
    print("\n— 읽을 수 없는 그림 파일: 원본을 놓고 다시 찍기 안내를 남김 —")
    ctx, page = start(browser, url)
    try:
        add_photo(page, "photo-bad", readable=False)
        flush(page, times=5)
        left = pending(page)
        ok(len(left) == 1 and left[0]["fails"] == 1, "연달아 불러도 한 번만 시도(간격 없이 3번을 다 쓰지 않음)")
        ok(retakes(memory_state(page)) == [], "몇 번 더 해 보기 전에는 다시 찍기로 넘기지 않음")
        flush(page, force=True, times=2)
        ok(pending(page) == [], "세 번째 실패 뒤 읽을 수 없는 원본은 대기열에서 내림")
        ok(retakes(memory_state(page)) == [(STOP, "BEFORE", "UNREADABLE")], "어느 접수의 어느 단계였는지 안내로 남김")
        ok(retakes(disk_state(page)) == [(STOP, "BEFORE", "UNREADABLE")], "안내를 암호화 상태에 저장함")
        expect(page.locator(".toast.bad")).to_contain_text("다시 찍어 주세요")
        box = page.locator(".photo-retake")
        expect(box).to_contain_text("저장하지 못한 사진 1장")
        expect(box).to_contain_text("수거 전")

        route(page, "#/home")
        banner = page.locator("section.photo-retake")
        expect(banner).to_contain_text("다시 찍어야 하는 사진 1장")
        page.reload()
        unlock(page)
        route(page, "#/home")
        expect(page.locator("section.photo-retake")).to_contain_text("다시 찍어야 하는 사진 1장")
        ok(True, "앱을 다시 열어도 다시 찍기 안내가 남음")
        page.locator("section.photo-retake").get_by_role("button", name="1번 사진 다시 찍으러 가기", exact=True).click()
        expect(page.locator(".photo-retake")).to_contain_text("저장하지 못한 사진 1장")
        ok(page.evaluate("location.hash") == f"#/stop/{STOP}", "안내의 단추로 그 접수에 바로 감")

        add_photo(page, "photo-after", phase="AFTER")
        flush(page)
        ok(retakes(memory_state(page)) == [(STOP, "BEFORE", "UNREADABLE")], "다른 단계 사진으로는 안내가 사라지지 않음")
        add_photo(page, "photo-good")
        flush(page)
        ok(retakes(disk_state(page)) == [] and saved_photos(page) == ["photo-after", "photo-good"], "같은 단계를 다시 찍어 저장하면 안내가 사라짐")
        expect(page.locator(".photo-retake")).to_have_count(0)
    finally:
        ctx.close()


def retake_notice_can_be_dismissed(browser, url):
    print("\n— 다시 찍을 수 없으면 사람이 안내를 지움 · 붙일 접수가 없는 사진 —")
    ctx, page = start(browser, url)
    try:
        add_photo(page, "photo-bad", readable=False)
        flush(page, force=True, times=3)
        page.locator(".photo-retake").get_by_role("button", name="다시 찍지 않고 안내 지우기", exact=True).click()
        expect(page.locator(".photo-retake")).to_have_count(0)
        ok(retakes(disk_state(page)) == [], "지운 안내는 저장된 상태에서도 사라짐")

        add_photo(page, "photo-lost", stop_id="workflow-gone")
        flush(page)
        ok(pending(page) == [] and retakes(disk_state(page)) == [("workflow-gone", "BEFORE", "NO_STOP")], "붙일 접수가 없는 사진은 안내로 남김")
        ok(saved_photos(page) == [], "붙일 접수가 없는 사진은 저장하지 않음")
        route(page, "#/home")
        banner = page.locator("section.photo-retake")
        expect(banner).to_contain_text("다시 찍어야 하는 사진 1장")
        expect(banner.get_by_role("button", name="1번 사진 다시 찍으러 가기", exact=True)).to_have_count(0)
        banner.get_by_role("button", name="접수를 찾지 못한 사진 안내 지우기", exact=True).click()
        expect(page.locator("section.photo-retake")).to_have_count(0)
        ok(retakes(disk_state(page)) == [], "갈 접수가 없는 안내는 확인만으로 지움")
    finally:
        ctx.close()


CASES = (store_failure_keeps_photo, manual_retry_ignores_wait, stuck_photo_does_not_block_later, lock_does_not_wait_for_retry,
         unreadable_photo_asks_retake, retake_notice_can_be_dismissed)


def main():
    with mobile_server() as url, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("CHROME", "/usr/bin/google-chrome"), headless=True)
        try:
            for case in CASES:
                if not sys.argv[1:] or case.__name__ in sys.argv[1:]:
                    case(browser, url)
        finally:
            browser.close()
    print(f"\n통과 {passed}개")


if __name__ == "__main__":
    main()
