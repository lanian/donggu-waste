"""결과 보내기: D-코드 저장 실패 때 성공·개인정보 삭제 안내 금지와 재시도, 첫 공유 취소 뒤 수정 가능 상태 유지.

실행: python tests/test_mobile_result_release.py [시험 이름 ...] (CHROME=Chromium 실행 파일, 이름 없으면 전부)
실제 PIN·암호화 IndexedDB를 쓰고, 자료는 모두 가상 자료다.
"""
from __future__ import annotations

import sys

from playwright.sync_api import expect, sync_playwright

from support.servers import mobile_server, unlock
from support.mobile import daylist, event, open_mobile, seed, stop
from support.browser import launch_browser
from support.checks import ok, passed

CODE = "ABCDEFGH"


def route(page, hash_):
    page.evaluate("async h => { location.hash = h; await (await import('./core.js')).render(); }", hash_)


def disk_state(page):
    return page.evaluate("async () => (await import('./store.js')).getSecure('state')")


def memory_state(page):
    return page.evaluate("async () => JSON.parse(JSON.stringify((await import('./core.js')).st))")


def break_storage(page):
    page.evaluate("""() => { window.__releasePut = IDBObjectStore.prototype.put;
        IDBObjectStore.prototype.put = function (value, key) {
            if (key === 's:state') throw new DOMException('synthetic release quota', 'QuotaExceededError');
            return window.__releasePut.apply(this, arguments); }; }""")


def restore_storage(page):
    page.evaluate("() => { IDBObjectStore.prototype.put = window.__releasePut; }")


def export_entry(first=1, last=1, code=CODE):
    return {"from": first, "to": last, "code": code, "name": f"DG_R_가상_{first}-{last}.dgr", "at": "2026-11-20T00:00:00.000Z", "confirmed": False}


def enter_code(page, code=CODE):
    page.get_by_label("결과 반영 코드 (D-)").fill(code)
    page.get_by_role("button", name="결과 반영 코드 입력", exact=True).click()


# ------------------------------------------------------------ 1. D-코드 저장 실패
def release_save_failure(browser, url):
    print("\n— D-코드: 저장 실패 때 완료로 알리지 않고 같은 코드로 재시도 —")
    ctx, page = open_mobile(browser, url)
    try:
        today = page.evaluate("async () => (await import('./core.js')).todayKST()")
        seed(page, {"daylist": daylist(today, [stop(1, today)]), "events": [event(1, outcome="DONE")], "exports": [export_entry()]})
        route(page, "#/export")
        break_storage(page)
        enter_code(page)
        page.wait_for_function("async () => (await import('./core.js')).saveFailed === true")
        expect(page.get_by_text("PC 반영이 확인되었습니다", exact=False)).to_have_count(0)
        expect(page.get_by_text("개인정보를 이 휴대폰에서 지웠습니다", exact=False)).to_have_count(0)
        ok(True, "저장 실패 때 'PC 반영 확인'·'개인정보를 지웠습니다'를 띄우지 않음")
        alert = page.locator(".code-card [role=alert]")
        expect(alert).to_contain_text("저장하지 못했습니다")
        expect(alert).to_contain_text("같은 코드")
        ok(True, "저장 실패와 같은 코드로 재시도하라는 안내가 코드 칸에 남음")
        mem = memory_state(page)
        ok(mem["exports"][0]["confirmed"] is False and mem["releasedSeq"] == 0 and mem["daylist"]["stops"][0]["name"] == "가상 주민 1"
           and not mem["daylist"]["stops"][0].get("pii_purged"), "화면의 상태도 저장된 내용 그대로(미확인·개인정보 유지)")
        expect(page.get_by_label("결과 반영 코드 (D-)")).to_have_value(CODE)

        # 앱을 다시 열어 기존 PIN으로 확인: 미확인이고 가상 주민 이름이 남아 있다 → 화면 안내와 같은 상태
        page.reload()
        unlock(page)
        stored = disk_state(page)
        ok(stored["exports"][0]["confirmed"] is False and stored["releasedSeq"] == 0 and stored["daylist"]["stops"][0]["name"] == "가상 주민 1",
           "다시 열어도 결과는 미확인·개인정보는 그대로(안내와 실제 저장 상태가 같음)")

        # 같은 D-코드로 재시도 → 저장 성공 뒤에만 완료 안내
        route(page, "#/export")
        break_storage(page)
        enter_code(page)
        page.wait_for_function("async () => (await import('./core.js')).saveFailed === true")
        expect(page.locator(".code-card [role=alert]")).to_contain_text("저장하지 못했습니다")
        restore_storage(page)
        page.get_by_role("button", name="결과 반영 코드 입력", exact=True).click()
        expect(page.get_by_text("PC 반영이 확인되었습니다 · 끝난 1곳의 개인정보를 이 휴대폰에서 지웠습니다", exact=False)).to_be_visible()
        ok(True, "저장소가 돌아온 뒤 같은 D-코드로 다시 눌러 확인 완료")
        stored = disk_state(page)
        ok(stored["exports"][0]["confirmed"] is True and stored["releasedSeq"] == 1 and stored["daylist"]["stops"][0].get("pii_purged")
           and stored["daylist"]["stops"][0].get("name") != "가상 주민 1", "성공 뒤 저장된 상태: 확인됨·개인정보 정리됨")
        ok(not page.evaluate("async () => (await import('./core.js')).saveFailed"), "저장 실패 표시가 풀림")
        page.reload()
        unlock(page)
        stored = disk_state(page)
        ok(stored["exports"][0]["confirmed"] is True and stored["releasedSeq"] == 1 and stored["daylist"]["stops"][0].get("pii_purged")
           and "가상 주민 1" not in str(stored["daylist"]["stops"][0]), "앱을 다시 열어도 확인 상태와 개인정보 정리가 유지됨")
    finally:
        ctx.close()


def release_double_tap(browser, url):
    print("\n— D-코드: 저장 중 두 번 눌러도 한 번만 처리 —")
    ctx, page = open_mobile(browser, url)
    try:
        today = page.evaluate("async () => (await import('./core.js')).todayKST()")
        seed(page, {"daylist": daylist(today, [stop(1, today)]), "events": [event(1, outcome="DONE")], "exports": [export_entry()]})
        route(page, "#/export")
        page.get_by_label("결과 반영 코드 (D-)").fill(CODE)
        button = page.get_by_role("button", name="결과 반영 코드 입력", exact=True)
        button.evaluate("b => { b.click(); b.click(); }")
        expect(page.get_by_text("PC 반영이 확인되었습니다", exact=False)).to_be_visible()
        stored = disk_state(page)
        ok(stored["exports"][0]["confirmed"] is True and stored["releasedSeq"] == 1, "정상 저장에서는 바로 확인 완료")
    finally:
        ctx.close()


def right_code_clears_the_wrong_code_alert(browser, url):
    print("\n— 틀린 코드 뒤 맞는 코드: 앞의 오류 알림이 남지 않음 —")
    ctx, page = open_mobile(browser, url)
    try:
        today = page.evaluate("async () => (await import('./core.js')).todayKST()")
        photo = {"request_id": "workflow-1", "kind": "PHOTO_META",
                 "body": {"photo_id": "photo-1", "phase": "BEFORE", "sha256": "0" * 64, "bytes": 3, "line_id": None}}
        seed(page, {"daylist": daylist(today, [stop(1, today)]), "events": [photo, event(1, outcome="DONE")], "exports": [export_entry(1, 2)],
                    "photoExports": [{"code": "HGFEDCBA", "ids": ["photo-1"], "name": "DG_P_가상.dgp", "at": "2026-11-20T00:00:00.000Z"}]})
        route(page, "#/export")
        alert = page.locator(".toast.bad")
        enter_code(page, "ZZZZZZZZ")
        expect(alert).to_have_count(1)
        enter_code(page)
        expect(page.get_by_text("PC 반영이 확인되었습니다", exact=False)).to_be_visible()
        expect(alert).to_have_count(0)
        ok(True, "결과 반영 코드가 맞으면 앞의 빨간 알림이 사라짐")

        def photo_code(code):
            page.locator(".photo-code-card").evaluate("card => { card.open = true; }")
            page.get_by_label("사진 회수 코드 (P-)").fill(code)
            page.get_by_role("button", name="사진 회수 코드 입력", exact=True).click()
        photo_code("ZZZZZZZZ")
        expect(alert).to_have_count(1)
        photo_code("HGFEDCBA")
        expect(page.get_by_text("사진 1장 회수가 확인되었습니다", exact=False)).to_be_visible()
        expect(alert).to_have_count(0)
        ok(True, "사진 회수 코드도 같다([오늘 자료 정리]를 가리지 않음)")

        # 코드와 상관없는 오류는 직접 닫을 때까지 남아야 한다
        photo_code("ZZZZZZZZ")
        page.evaluate("async () => (await import('./core.js')).toast('가상 저장 오류', 'bad')")
        photo_code("HGFEDCBA")
        expect(page.get_by_text("사진 1장 회수가 확인되었습니다", exact=False).last).to_be_visible()
        expect(alert).to_have_text("가상 저장 오류닫기 ✕")
        ok(True, "코드와 상관없는 오류 알림은 지우지 않음")
    finally:
        ctx.close()


# ------------------------------------------------------------ 2. 첫 공유 취소
SHARE_STUB = """mode => {
    window.__shares = [];
    navigator.canShare = () => true;
    navigator.share = async data => {
        window.__shares.push(data.files[0].name);
        if (window.__shareMode === 'cancel') throw new DOMException('synthetic share cancel', 'AbortError');
    };
    window.__shareMode = mode;
}"""


def field_stop(date):
    return {"request_id": "field-1", "receipt_no": "현장-1", "seq": 1, "req_ver": 0, "assign_ver": 1, "status": "ASSIGNED", "planned_date": date,
            "name": "가상 현장 주민", "phone": "01000000001", "address": "가상시 가상동 현장길 1", "dong": "가상동", "field": True,
            "items": [{"line_id": "field-line-1", "name": "가상 의자", "spec": "시험용", "unit": "EA", "unit_label": "개", "qty": 1,
                       "price_status": "CONFIRMED", "unit_price": 1000, "amount": 1000}]}


def editable(page):
    return page.evaluate("async () => !!(await import('./core.js')).fieldEditable('field-1')")


def share_cancel_keeps_editable(browser, url):
    print("\n— 첫 결과 파일 공유 취소: 보낼 기록과 접수 수정 가능 상태 유지 —")
    ctx, page = open_mobile(browser, url)
    try:
        today = page.evaluate("async () => (await import('./core.js')).todayKST()")
        seed(page, {"daylist": daylist(today, []), "fieldStops": [field_stop(today)],
                    "events": [{"request_id": "field-1", "kind": "FIELD_INTAKE", "body": {"name": "가상 현장 주민"}}]})
        ok(editable(page), "내보내기 전 현장 접수는 수정 가능")
        route(page, "#/export")
        expect(page.get_by_text("보낼 기록 1건", exact=False).first).to_be_visible()
        page.evaluate(SHARE_STUB, "cancel")
        page.get_by_role("button", name="결과 파일 만들어 보내기 (1건)", exact=True).click()
        expect(page.get_by_text("보내기를 취소했습니다", exact=False)).to_be_visible()
        ok(page.evaluate("() => window.__shares.length") == 1, "공유창이 한 번 열렸고 취소됨")
        expect(page.get_by_text("보낼 기록 1건", exact=False).first).to_be_visible()
        expect(page.get_by_text("확인 대기 1건", exact=False)).to_have_count(0)
        ok(True, "취소 뒤에도 '보낼 기록 1건'(확인 대기로 바뀌지 않음)")
        ok(editable(page), "취소 뒤에도 현장 접수 수정 가능")
        stored = disk_state(page)
        ok(stored["exports"] == [] and stored["releasedSeq"] == 0, "취소한 파일의 확인 정보는 저장에 남지 않음")
        expect(page.get_by_role("button", name="결과 파일 만들어 보내기 (1건)", exact=True)).to_be_enabled()

        # 이번에는 실제로 보낸다 → 그 파일의 코드는 유효하게 남고, 다음 공유를 취소해도 지워지지 않는다
        page.evaluate("() => { window.__shareMode = 'send'; }")
        page.get_by_role("button", name="결과 파일 만들어 보내기 (1건)", exact=True).click()
        expect(page.get_by_text("확인 대기 1건", exact=False).first).to_be_visible()
        sent = disk_state(page)["exports"]
        ok(len(sent) == 1 and not sent[0]["confirmed"], "실제로 보낸 파일은 확인 대기로 남음")
        ok(not editable(page), "내보낸 뒤에는 현장 접수를 직접 고치지 않음(PC가 받았을 수 있음)")
        page.evaluate("""async () => { const C = await import('./core.js');
            await C.addEvent(C.st.fieldStops[0], 'FIELD_MEMO', { text: '가상 메모' }); await C.render(); }""")
        page.evaluate("() => { window.__shareMode = 'cancel'; }")
        page.get_by_role("button", name="결과 파일 만들어 보내기 (2건)", exact=True).click()
        expect(page.get_by_text("보내기를 취소했습니다", exact=False)).to_be_visible()
        stored = disk_state(page)
        ok([x["code"] for x in stored["exports"]] == [sent[0]["code"]], "앞서 실제로 내보낸 파일의 확인 정보는 그대로")
        expect(page.get_by_text("보낼 기록 1건 · 확인 대기 1건", exact=False).first).to_be_visible()
        ok(not editable(page), "이미 내보낸 접수는 뒤의 공유 취소로 다시 수정 가능해지지 않음")
        enter_code(page, sent[0]["code"])
        expect(page.get_by_text("PC 반영이 확인되었습니다", exact=False)).to_be_visible()
        stored = disk_state(page)
        ok(stored["exports"][0]["confirmed"] is True and stored["releasedSeq"] == 1, "앞서 내보낸 파일의 D-코드는 계속 유효")
    finally:
        ctx.close()


CASES = (release_save_failure, release_double_tap, right_code_clears_the_wrong_code_alert, share_cancel_keeps_editable)


def main():
    with mobile_server() as url, sync_playwright() as pw:
        browser = launch_browser(pw)
        try:
            for case in CASES:
                if not sys.argv[1:] or case.__name__ in sys.argv[1:]:
                    case(browser, url)
        finally:
            browser.close()
    print(f"\n통과 {passed()}개")


if __name__ == "__main__":
    main()
