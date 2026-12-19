"""휴대폰: 되돌리기 어려운 일은 저장이 끝난 뒤에만 완료를 알린다.

- 결과 파일 만들기: 확인 정보(D-코드)를 저장하지 못하면 공유창을 열지 않고 파일도 내보내지 않는다.
  보낸 파일의 D-코드를 이 휴대폰이 모르면, PC가 반영을 확인해 줘도 결과를 확인 상태로 바꿀 수 없다.
- 단독 방식 접수 취소: 저장하지 못하면 '취소로 기록했습니다' 대신 아직 저장되지 않았다고 알린다.
- 단독 방식 보관기간 정리: 저장하지 못하면 '개인정보를 지웠습니다'라고 하지 않는다(앱을 닫으면 저장된 쪽에는 남아 있음).

실행: python tests/test_mobile_save_notice.py [시험 이름 ...] (CHROME=Chromium 실행 파일, 이름 없으면 전부)
실제 PIN·암호화 IndexedDB를 쓰고, 자료는 모두 가상 자료다.
"""
from __future__ import annotations

import os
import sys

from playwright.sync_api import expect, sync_playwright

from test_mobile_result_release import SHARE_STUB, break_storage, disk_state, memory_state, restore_storage, route
from support.servers import mobile_server, unlock
from test_workflow_mobile import daylist, event, open_mobile, seed, stop

NOT_SAVED = "아직 저장되지 않았습니다"
passed = 0


def ok(condition, message):
    global passed
    if not condition:
        raise AssertionError("실패: " + message)
    passed += 1
    print("  ✓", message, flush=True)


def result_file_save_failure(browser, url):
    print("\n— 결과 파일: 확인 정보를 저장하지 못하면 보내지 않음 —")
    ctx, page = open_mobile(browser, url)
    try:
        today = page.evaluate("async () => (await import('./core.js')).todayKST()")
        seed(page, {"daylist": daylist(today, [stop(1, today)]), "events": [event(1, outcome="DONE")]})
        route(page, "#/export")
        page.evaluate(SHARE_STUB, "send")
        break_storage(page)
        page.get_by_role("button", name="결과 파일 만들어 보내기 (1건)", exact=True).click()
        expect(page.get_by_text("확인 정보를 저장하지 못해", exact=False).first).to_be_visible()
        ok(page.evaluate("() => window.__shares.length") == 0, "저장 실패 때 공유창을 열지 않음(파일이 휴대폰을 떠나지 않음)")
        ok(memory_state(page)["exports"] == [], "화면 상태에도 보내지 않은 파일의 확인 정보를 남기지 않음")
        expect(page.get_by_text("확인 대기 1건", exact=False)).to_have_count(0)
        ok(True, "기록은 '보낼 기록'으로 남고 '확인 대기'로 바뀌지 않음")

        restore_storage(page)
        page.get_by_role("button", name="결과 파일 만들어 보내기 (1건)", exact=True).click()
        expect(page.get_by_text("확인 대기 1건", exact=False).first).to_be_visible()
        ok(page.evaluate("() => window.__shares.length") == 1, "저장소가 돌아온 뒤 다시 누르면 공유창이 열림")
        sent = disk_state(page)["exports"]
        ok(len(sent) == 1 and not sent[0]["confirmed"], "보낸 파일의 확인 정보가 저장됨(D-코드로 확인 가능)")
    finally:
        ctx.close()


def solo_cancel_save_failure(browser, url):
    print("\n— 단독 방식 접수 취소: 저장 실패 때 완료로 알리지 않음 —")
    ctx, page = open_mobile(browser, url)
    try:
        today = page.evaluate("async () => (await import('./core.js')).todayKST()")
        seed(page, {"mode": "SOLO", "requests": [stop(1, today)]}, registered=False)
        route(page, "#/stop/workflow-1")
        break_storage(page)
        page.get_by_role("button", name="접수 취소", exact=True).click()
        page.get_by_label("취소 사유").fill("가상 사유")
        page.get_by_role("dialog").get_by_role("button", name="취소로 기록").click()
        expect(page.locator(".toast.bad")).to_contain_text(NOT_SAVED)
        expect(page.get_by_text("취소로 기록했습니다", exact=False)).to_have_count(0)
        ok(True, "저장 실패 때 '취소로 기록했습니다' 대신 저장되지 않았다고 알림")
        ok(memory_state(page)["requests"][0]["status"] == "CANCELLED", "취소는 화면(메모리)에 남아 다음 저장 때 다시 쓰임")
        # 앱을 다시 열면(메모리의 복구 사본이 사라짐) 실제 저장된 쪽은 취소 전 → '저장되지 않았다'는 안내가 맞았다
        page.reload()
        unlock(page)
        ok(disk_state(page)["requests"][0]["status"] == "ASSIGNED", "다시 열어 보면 실제로 저장된 상태는 취소 전(안내와 일치)")
    finally:
        ctx.close()


def solo_purge_save_failure(browser, url):
    print("\n— 단독 방식 보관기간 정리: 저장 실패 때 '지웠습니다'라고 하지 않음 —")
    ctx, page = open_mobile(browser, url)
    try:
        # 보관기간(30일)이 지난, 오래전에 취소된 가상 접수 + 그 뒤에 만든 백업 → 개인정보 지우기 대상
        old = "2026-01-05"
        done_at = "2026-01-05T03:00:00.000Z"
        seed(page, {"mode": "SOLO", "retentionDays": 30, "lastBackupAt": "2026-02-01T00:00:00.000Z",
                    "requests": [stop(1, old, status="CANCELLED", cancel_reason="가상 사유", cancelled_at=done_at, updated_at=done_at, received_at=done_at)]},
             registered=False)
        route(page, "#/home")
        button = page.get_by_role("button", name="1건 개인정보 지우기", exact=True)
        expect(button).to_be_visible()
        break_storage(page)
        button.click()
        page.get_by_role("dialog").get_by_role("button", name="지우기", exact=True).click()
        expect(page.locator(".toast.bad")).to_contain_text(NOT_SAVED)
        expect(page.get_by_text("개인정보를 지웠습니다", exact=False)).to_have_count(0)
        ok(True, "저장 실패 때 '개인정보를 지웠습니다'를 띄우지 않음")
        page.reload()
        unlock(page)
        ok(disk_state(page)["requests"][0]["name"] == "가상 주민 1", "다시 열어 보면 저장된 쪽에는 아직 남아 있음(안내와 일치)")
    finally:
        ctx.close()


CASES = (result_file_save_failure, solo_cancel_save_failure, solo_purge_save_failure)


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
