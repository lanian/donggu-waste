"""가상 자료·실제 앱으로 PC 알림 이동, 휴대폰 초기 스크립트 장애/보관함 지연과 수동 재시도를 확인한다."""
import json
import re
import unittest

from playwright.sync_api import expect, sync_playwright
from support.browser import launch_browser
from support.pc_api import api
from support.servers import ROOT
from support.servers import PIN, mobile_server, pc_server
from support.mobile import seed, stop


class RecoveryUI(unittest.TestCase):
    def setUp(self):
        pw = self.enterContext(sync_playwright())
        browser = launch_browser(pw)
        self.addCleanup(browser.close)
        self.context = browser.new_context(service_workers="block", viewport={"width": 390, "height": 844})
        self.page = self.context.new_page()

    def test_request_warnings_are_scoped_and_keyboard_accessible(self):
        url = self.enterContext(pc_server())
        p = self.page
        p.set_viewport_size({"width": 1366, "height": 768})
        api(self.context, url, "setup", {"username": "owner", "display_name": "가상 사용자", "password": "test-only-master-8231"})
        fee = next(x for x in json.loads((ROOT / "data/fee_table.json").read_text("utf8"))["rows"] if x["status"] == "CONFIRMED")
        request = api(self.context, url, "requests", {"name": "가상배출", "address": "미지정 시험로", "dong": "",
            "phone": "01000001000", "items": [{"fee_rate_id": fee["id"], "qty": 1}]})
        p.goto(url + "#/requests")
        q = p.locator("#rq-q")
        q.fill("가상배출")
        q.press("Enter")
        link = p.get_by_role("link", name=re.compile("행정동 확인"))
        expect(link).to_be_visible()
        link.press("Enter")
        expect(p.get_by_label("행정동", exact=True)).to_be_focused()
        expect(p.get_by_text("행정동을 정하지 못했습니다.", exact=False)).to_be_visible()
        p.go_back()
        expect(q).to_have_value("가상배출")
        expect(link).to_be_visible()
        p.evaluate("async()=> (await import('/core.js')).toast('이 화면에서만 표시', true)")
        close = p.get_by_role("button", name="알림 닫기", exact=True)
        close.press("Enter")
        expect(p.locator(".toast.bad")).to_have_count(0)
        p.evaluate("""async r=>{const C=await import('/core.js');
            C.toast('이 화면에서만 표시',true); C.toast('수납 재검토',true,r); C.go('#/dispatch');}""",
            {"id": request["id"], "receipt_no": request["receipt_no"]})
        expect(p.get_by_text("이 화면에서만 표시")).to_have_count(0)
        target = p.locator(".toast.bad")
        expect(target).to_contain_text(request["receipt_no"])
        # 화면을 다 그리면 초점이 제목으로 옮겨진다. 그 전에 누르면 Enter가 링크에 닿지 않는다.
        expect(p.get_by_role("heading", name="배정·노선", level=1)).to_be_focused()
        target.get_by_role("link", name="해당 건 열기").press("Enter")
        expect(p.get_by_label("행정동", exact=True)).to_be_visible()
        expect(target).to_have_count(0)
        p.go_back()
        p.go_back()
        expect(q).to_have_value("가상배출")

    def test_mobile_delayed_or_failed_script_retries_without_losing_work(self):
        url = self.enterContext(mobile_server())
        p = self.page
        p.goto(url)
        p.get_by_placeholder("숫자 6자리 이상").fill(PIN)
        p.get_by_placeholder("한 번 더", exact=True).fill(PIN)
        p.get_by_role("button", name="PIN 설정", exact=True).click()
        expect(p.get_by_role("button", name="이 휴대폰만으로 사용")).to_be_visible()
        today = p.evaluate("import('./core.js').then(C=>C.todayKST())")
        seed(p, {"mode": "SOLO", "intakeDraft": {"address": "가상 초안"},
                 "requests": [stop(1, today)], "events": [{"request_id": "workflow-1", "kind": "FIELD_MEMO",
                 "body": {"text": "미전송 가상 기록"}}]}, registered=False)
        held = []
        p.route("**/vendor/jsQR.js", lambda route: held.append(route), times=1)
        p.reload(wait_until="commit")
        start = p.locator("#mobile-start")
        expect(start).to_contain_text("앱 파일")
        expect(start).to_contain_text(re.compile(r"[1-9]\d*초"))
        self.assertEqual(len(held), 1, "기다리는 동안 자동 재시도 금지")
        held[0].continue_()
        expect(p.get_by_placeholder("PIN", exact=True)).to_be_visible()
        expect(start).to_have_count(0)
        p.route("**/app.js", lambda route: route.abort(), times=1)
        p.reload()
        expect(start).to_contain_text("파일을 불러오지 못했습니다")
        start.get_by_role("link", name="다시 불러오기", exact=True).click()
        p.get_by_placeholder("PIN", exact=True).fill(PIN)
        p.get_by_role("button", name="잠금 해제", exact=True).click()
        expect(p.get_by_role("region", name="자주 쓰는 기능")).to_be_visible()
        self.assertEqual(p.evaluate("""async()=>{const {st}=await import('./core.js');
            return [st.intakeDraft.address,st.events[0].body.text,st.events.length,st.releasedSeq||0]}"""),
            ["가상 초안", "미전송 가상 기록", 1, 0])
        expect(start).to_have_count(0)

    def test_static_recovery_link_and_storage_stage(self):
        url = self.enterContext(mobile_server())
        p = self.page
        p.route("**/*.js", lambda route: route.abort())
        p.goto(url)
        expect(p.get_by_role("link", name="다시 불러오기", exact=True)).to_be_visible()
        p.unroute("**/*.js")
        p.add_init_script("""{const open = IDBFactory.prototype.open; IDBFactory.prototype.open=function(...args){
          const pending={};window.resumeOpen=()=>{const req=open.apply(this,args);
          for(const key of ['onsuccess','onerror','onupgradeneeded','onblocked'])req[key]=e=>{
            for(const k of ['result','error','transaction'])try{pending[k]=req[k]}catch{}
            pending[key]?.call(pending,e)}};
          return pending;
        }}""")
        p.reload(wait_until="domcontentloaded")
        expect(p.get_by_text("자료를 여는 중", exact=False).first).to_be_visible(timeout=10000)
        expect(p.get_by_text(re.compile(r"[1-9]\d*초 경과")).first).to_be_visible(timeout=10000)
        p.evaluate("window.resumeOpen()")
        expect(p.get_by_placeholder("숫자 6자리 이상")).to_be_visible()
        expect(p.locator("#mobile-start")).to_have_count(0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
