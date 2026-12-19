"""단독 마감 화면: 같은 회차에 마감 성공과 자동 백업 실패 사유를 함께 보여 주고, 백업 재시도가 마감·이월을 중복하지 않는다.

실행: python tests/test_solo_close_backup_ui.py (CHROME=Chromium 실행 파일). 임시 PC 서버·임시 암호화 DB·가상 접수만 쓴다.
"""
import os
import unittest

from playwright.sync_api import expect, sync_playwright
from test_dong_work_e2e import api
from support.servers import pc_server


class SoloCloseBackupUI(unittest.TestCase):
    def test_backup_failure_is_shown_with_the_round_and_retry_keeps_one_round(self):
        with (pc_server() as url, sync_playwright() as pw,
              pw.chromium.launch(executable_path=os.environ.get("CHROME") or pw.chromium.executable_path) as browser):
            admin = browser.new_context(service_workers="block", viewport={"width": 1440, "height": 1000})
            admin.route("**/*", lambda route: route.continue_() if route.request.url.startswith(url) else route.abort())
            api(admin, url, "setup", {"username": "solo_backup_admin", "password": "solo-backup-test-123", "display_name": "가상 담당"})
            api(admin, url, "settings", {"close_approval_required": False})
            today = api(admin, url, "bootstrap")["today"]
            api(admin, url, "requests", {"name": "가상 이월 주민", "phone": "010-0000-7101", "address": "가상시 동구 마감로 1",
                                         "planned_date": today, "items": [{"name": "가상 의자", "qty": 1}]})
            page = admin.new_page()
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(url + "#/close")
            page.get_by_placeholder("마감 메모").fill("가상 단독 마감")
            page.get_by_role("button", name="마감 기록", exact=True).click()
            page.get_by_role("dialog").get_by_role("button", name="마감 기록", exact=True).click()

            failed = page.locator('[data-close-backup="failed"]')
            expect(failed).to_be_visible()
            expect(failed).to_contain_text("1회차 마감은 기록되었습니다")
            expect(failed).to_contain_text("자동 백업은 완료되지 않았습니다")
            expect(failed).to_contain_text("백업 키")
            expect(failed.get_by_role("link", name="백업 설정 열기 →")).to_have_attribute("href", "#/settings/backup")
            expect(page.get_by_text("단독 마감을 기록했습니다 (1회차 · 이월 1건)", exact=False)).to_be_visible()
            expect(page.get_by_text("단독 마감을 완료했습니다", exact=False)).to_have_count(0)
            history = page.get_by_role("row").filter(has_text="가상 단독 마감")
            expect(history).to_contain_text("단독 마감 완료")
            expect(history).to_contain_text("백업 실패")

            def state():
                d = api(admin, url, "close?date=" + today)
                return len(d["closes"]), d["closes"][-1]["carried"], d["closes"][-1]["backup"], len(d["carry"])

            self.assertEqual(state()[:2], (1, 1))
            self.assertFalse(state()[2]["ok"])

            # 다시 열어도 같은 회차에 실패 사유가 남아 있다
            page.reload()
            expect(failed).to_contain_text("백업 키")

            # 키가 없는 채로 다시 시도: 실패 사유만 다시 보이고 회차·이월은 그대로
            failed.get_by_role("button", name="백업 다시 시도", exact=True).click()
            expect(page.get_by_text("자동 백업이 다시 실패했습니다", exact=False)).to_be_visible()
            expect(failed).to_be_visible()
            self.assertEqual(state()[:2], (1, 1))

            # 관리자가 백업 키를 만든 뒤 다시 시도 → 같은 회차의 백업이 완료로 바뀐다
            api(admin, url, "backup-key", {"password": "synthetic-backup-key-pass-123"})
            failed.get_by_role("button", name="백업 다시 시도", exact=True).click()
            # 실제 암호화 백업을 만들므로 기본 5초보다 오래 걸릴 수 있다(로컬 반복 실행에서 한 번 넘김)
            expect(page.locator('[data-close-backup="ok"]')).to_contain_text("1회차 자동 백업 완료", timeout=30000)
            expect(failed).to_have_count(0)
            count, carried, backup, _ = state()
            self.assertEqual((count, carried, backup["ok"]), (1, 1, True))
            self.assertTrue(backup["file"].endswith(".dgabk"))
            expect(page.get_by_role("row").filter(has_text="가상 단독 마감")).not_to_contain_text("백업 실패")
            # 화면 밖에서 같은 요청이 한 번 더 와도 새 백업·새 회차를 만들지 않는다
            again = api(admin, url, "close/backup", {"date": today})
            self.assertTrue(again["already"])
            self.assertEqual(again["backup"]["file"], backup["file"])
            self.assertEqual(state()[:2], (1, 1))
            self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
