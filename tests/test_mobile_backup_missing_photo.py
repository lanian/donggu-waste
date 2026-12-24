"""원본이 없는 사진 기록이 있는 휴대폰의 백업·복원 안내 회귀.

사진 없이 만든 백업을 복원하면 사진 기록(PHOTO_META)만 있고 원본이 없다. 예전에는 그 뒤 기본 백업(사진 포함)이
"포함할 사진을 찾지 못했습니다"로 계속 실패했고, 복원할 때도 원본이 없다는 말이 없었다.

실행: python tests/test_mobile_backup_missing_photo.py (CHROME=Chromium 실행 파일)
실제 PIN·암호화 IndexedDB를 쓰고, 자료는 모두 가상 자료다.
"""
from __future__ import annotations

import datetime as dt

from playwright.sync_api import expect, sync_playwright

from support.browser import launch_browser
from support.checks import ok, passed
from support.mobile import daylist, open_mobile, route, seed, stop
from support.servers import mobile_server

PASSWORD = "virtual-backup-pass"
CAPTURE = """() => {
    window.__backup = null;
    URL.createObjectURL = (blob) => { window.__backup = blob; return 'blob:virtual'; };
    HTMLAnchorElement.prototype.click = function () {};
}"""


def photo(photo_id):
    return {"request_id": "workflow-1", "kind": "PHOTO_META",
            "body": {"photo_id": photo_id, "phase": "BEFORE", "sha256": "0" * 64, "bytes": 3, "line_id": None}}


def make_backup(page):
    page.get_by_placeholder("백업 비밀번호 (12자 이상)").fill(PASSWORD)
    page.get_by_placeholder("한 번 더").fill(PASSWORD)
    page.get_by_role("button", name="암호화 백업 파일 만들기", exact=True).click()


def backup_photo_ids(page):
    page.wait_for_function("() => window.__backup", timeout=30000)
    return page.evaluate("""async (password) => {
        const B = await import('./backup.js');
        const bytes = new Uint8Array(await window.__backup.arrayBuffer());
        window.__backupBytes = Array.from(bytes);
        return Object.keys((await B.openBackup(bytes, password)).photos || {}).sort();
    }""", PASSWORD)


def main():
    with mobile_server() as url, sync_playwright() as pw:
        browser = launch_browser(pw)
        ctx, page = open_mobile(browser, url)
        try:
            today = page.evaluate("async () => (await import('./core.js')).todayKST()")
            seed(page, {"daylist": daylist(today, [stop(1, today)]), "events": [photo("have-1"), photo("gone-1"), photo("done-1")],
                        "recoveredPhotos": ["done-1"]})
            page.evaluate("async () => { await (await import('./store.js')).putSecureBytes('ph:have-1', new Uint8Array([1, 2, 3])); }")
            page.evaluate(CAPTURE)

            print("\n— 원본이 없는 사진이 있을 때 백업 —")
            route(page, "#/backup")
            make_backup(page)
            dialog = page.get_by_role("dialog")
            expect(dialog).to_contain_text("사진 2장의 원본이 이 휴대폰에 없습니다")
            expect(dialog).to_contain_text("나머지 1장")
            ok(True, "원본 없는 사진 수와 담을 수 있는 사진 수를 알려 주고 묻는다")
            dialog.get_by_role("button", name="취소", exact=True).click()
            expect(page.locator("main .msg").filter(has_text="백업을 만들지 않았습니다")).to_have_count(1)
            ok(page.evaluate("() => window.__backup") is None, "취소하면 백업 파일을 만들지 않는다")

            make_backup(page)
            page.get_by_role("dialog").get_by_role("button", name="빼고 백업", exact=True).click()
            ok(backup_photo_ids(page) == ["have-1"], "원본이 있는 사진만 담아 백업한다(예전에는 백업이 계속 실패)")
            expect(page.locator("main .msg").filter(has_text="원본이 없는 사진 2장은 담지 못했습니다")).to_have_count(1)
            ok(True, "만든 뒤에도 빠진 사진 수를 알려 준다")

            created = page.evaluate("""async (password) => (await (await import('./backup.js'))
                .openBackup(new Uint8Array(window.__backupBytes), password)).created_at""", PASSWORD)
            kst = dt.datetime.fromisoformat(created.replace("Z", "+00:00")).astimezone(dt.timezone(dt.timedelta(hours=9)))
            expect(page.locator("main .msg").filter(has_text=f"백업 파일 DG_B_{kst:%Y%m%d_%H%M}.dgb")).to_have_count(1)
            ok(True, "백업 파일 이름의 날짜·시각은 한국 시간이다")

            print("\n— 원본이 없는 사진 기록이 든 백업을 복원 —")
            buffer = bytes(page.evaluate("() => window.__backupBytes"))
            route(page, "#/backup")
            page.locator("input[type=file][accept^='.dgb']").set_input_files(
                {"name": "DG_B_virtual.dgb", "mimeType": "application/octet-stream", "buffer": buffer})
            page.get_by_placeholder("백업 비밀번호", exact=True).fill(PASSWORD)
            page.get_by_role("button", name="백업에서 복원", exact=True).click()
            dialog = page.get_by_role("dialog")
            expect(dialog).to_contain_text("합칩니다")
            expect(dialog).to_contain_text(f"{kst:%Y-%m-%d %H:%M} 백업")
            ok(True, "복원 확인 창의 백업 시각도 한국 시간이다")
            expect(dialog).to_contain_text("PC가 아직 회수하지 않은 사진 1장의 원본이 이 파일에도 이 휴대폰에도 없습니다")
            ok(True, "복원 전에 원본 없는 미회수 사진 수를 알려 준다(PC가 이미 회수한 사진은 세지 않는다)")
            dialog.get_by_role("button", name="복원하기", exact=True).click()
            expect(page.locator(".stop").first).to_be_visible(timeout=20000)
            ok(page.evaluate("async () => !!(await (await import('./store.js')).getSecureBytes('ph:have-1'))"), "복원 뒤에도 있던 사진 원본은 그대로")
        finally:
            ctx.close()
            browser.close()
    print(f"\n통과 {passed()}개")


if __name__ == "__main__":
    main()
