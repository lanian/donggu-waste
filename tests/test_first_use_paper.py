"""첫 관리자·수거폰이 종이 팀 목록 QR로 현장 업무를 시작한다. 임시 DB만 사용한다."""
import re

from playwright.sync_api import expect, sync_playwright

from support.browser import launch_browser
from support.pc_api import api
from test_guest_list_workflow import add_visit, install_camera, send_camera_image
from support.servers import PIN, mobile_server, pc_server


def main():
    with mobile_server() as pwa, pc_server() as office, sync_playwright() as pw:
        browser = launch_browser(pw)
        pc = browser.new_context(device_scale_factor=3)
        mobile = browser.new_context(viewport={"width": 360, "height": 640})
        try:
            desk = pc.new_page()
            desk.goto(office)
            desk.get_by_label("이름", exact=True).fill("시험 관리자")
            for password, refused in (("1111111111", "같은 글자"), ("admin-2026-paper", "아이디"), ("synthetic-paper-password", "")):
                for label in ("비밀번호", "비밀번호 확인"):
                    desk.get_by_label(label, exact=True).fill(password)
                desk.get_by_role("button", name="관리자 계정 만들기").click()
                if refused:
                    expect(desk.locator(".login .err")).to_contain_text(refused)
            expect(desk).to_have_url(office + "#/settings/start")
            desk.get_by_text("수거팀 추가·수정", exact=True).click()
            desk.get_by_label("새 팀 이름").fill("종이 시험팀")
            desk.get_by_role("button", name="추가", exact=True).click()
            expect(desk.get_by_text("사용 중인 팀 ·", exact=False)).to_contain_text("종이 시험팀")
            desk.get_by_role("link", name="다음 · 첫 배차표 준비").click()
            expect(desk.get_by_role("link", name="목록 전송 열기")).to_be_visible()
            config = api(pc, office, "bootstrap")
            crew = next(c for c in config["crews"] if c["name"] == "종이 시험팀")
            day, _, _, _, address = add_visit(pc, office, config["today"], crew["id"])
            desk.get_by_role("link", name="목록 전송 열기").click()
            with pc.expect_page() as opened:
                desk.get_by_role("button", name="팀 목록 QR 인쇄", exact=True).click()
            paper = opened.value
            expect(paper.get_by_role("button", name="팀 목록 QR 발급")).to_be_visible()
            expect(paper.get_by_role("img")).to_have_count(0)
            paper.get_by_role("button", name="팀 목록 QR 발급").click()
            key = paper.get_by_role("img", name="열쇠 QR", exact=True)
            parts = paper.locator("svg[data-part]")
            expect(key).to_be_visible()
            assert parts.count() >= 1
            expect(paper.locator("body")).not_to_contain_text(address)
            paper.emulate_media(media="print")
            expect(key).to_be_visible()
            expect(parts.first).to_be_visible()
            pdf = paper.pdf(prefer_css_page_size=True)
            assert len(re.findall(rb"/Type\s*/Page\b", pdf)) == 1 + (parts.count() + 5) // 6
            phone = mobile.new_page()
            phone.goto(pwa)
            # 쉬운 PIN은 막지 않고 한 번 묻는다. 다시 정하면 묻지 않는다.
            for pin in ("123456", PIN):
                phone.get_by_label("새 PIN", exact=True).fill(pin)
                phone.get_by_label("새 PIN 한 번 더").fill(pin)
                phone.get_by_role("button", name="PIN 설정").click()
                if pin != PIN:
                    warning = phone.get_by_role("dialog", name="쉬운 PIN입니다")
                    expect(warning.get_by_role("button", name="이 PIN 그대로 사용")).to_be_visible()
                    again = warning.get_by_role("button", name="다른 PIN으로 정하기")
                    expect(again).to_have_class(re.compile(r"\bprimary\b"))  # 권하는 쪽이 주 단추
                    again.click()
                    expect(phone.get_by_label("새 PIN", exact=True)).to_be_focused()
                    expect(phone.get_by_role("button", name="PIN 설정")).to_be_enabled()
            expect(phone.get_by_text("기관 업무폰이면", exact=False)).to_contain_text("기기 등록")
            entry = phone.get_by_role("button", name="종이 배차표에서 목록 받기", exact=True)
            expect(entry).to_be_visible()
            install_camera(phone)
            phone.wait_for_function("navigator.serviceWorker.controller !== null")
            mobile.set_offline(True)
            entry.click()
            # 열쇠보다 먼저 다른 QR·목록 QR을 비추면 열쇠부터 읽으라고만 안내한다
            expect(phone.locator("video")).to_have_js_property("paused", False)
            key_first = phone.get_by_text("열쇠 쪽지의 열쇠 QR부터 비춰 주세요.", exact=True)
            phone.evaluate("() => { window.realQr = window.jsQR; window.jsQR = () => ({ data: '가상 다른 QR' }); }")
            expect(key_first).to_be_visible()
            phone.evaluate("() => { window.jsQR = window.realQr; }")
            send_camera_image(phone, parts.first.screenshot())
            expect(key_first).to_be_visible()
            for attempt in range(2):
                expect(phone.locator("video")).to_have_js_property("paused", False)
                send_camera_image(phone, key.screenshot())
                expect(phone.get_by_text("열쇠 읽음", exact=True)).to_be_visible(timeout=15000)
                for i, frame in enumerate(parts.all()):
                    send_camera_image(phone, frame.screenshot())
                    if i + 1 < parts.count():
                        expect(phone.get_by_text(f"목록 QR {i+1} / {parts.count()}", exact=True)).to_be_visible()
                        expect(phone.get_by_text(f"{i+2}번 목록 QR", exact=False)).to_contain_text("배차표")
                confirm = phone.get_by_role("dialog")
                expect(confirm).to_contain_text("종이 시험팀", timeout=20000)
                expect(confirm).to_contain_text(day)
                expect(confirm).to_contain_text("수거 1곳")
                if attempt == 0:
                    confirm.get_by_role("button", name="취소").click()
                    assert phone.evaluate("import('./store.js').then(S => S.getSecure('guestList'))") is None
                    phone.get_by_role("button", name="종이 배차표에서 목록 받기", exact=True).click()
                else:
                    confirm.get_by_role("button", name="이 목록 받기").click()
            expect(phone.get_by_text(address, exact=False).first).to_be_visible()
            expect(phone.get_by_role("button", name="1번 수거 결과 기록")).to_be_visible()
            assert not phone.evaluate("import('./store.js').then(S => S.getRaw('device'))")
            ordinary = pc.new_page()
            ordinary.goto(paper.url.replace("mode=team", "mode=plain"))
            attach = ordinary.get_by_role("button", name="이 배차표에 팀 목록 QR 첨부")
            expect(attach).to_be_visible()
            batch_id = attach.get_attribute("data-batch")
            api(pc, office, "guest-work-lists", {"batch_id": batch_id, "print_stamp": "stale"}, status=400)
            expect(ordinary.locator("table.dispatch-stops")).to_contain_text(address)
            attach.click()
            expect(ordinary.get_by_role("img", name="열쇠 QR", exact=True)).to_be_visible()
            combined = ordinary.pdf(prefer_css_page_size=True)
            assert len(re.findall(rb"/Type\s*/Page\b", combined)) >= 3
            ordinary.get_by_role("link", name="개인정보 보호 인쇄", exact=True).click()
            expect(ordinary.locator("table.dispatch-stops")).not_to_contain_text(address)
            expect(ordinary.get_by_role("heading", name="수거 방문 순서")).to_be_visible()
            expect(ordinary.locator("#team-sheets svg")).to_have_count(0)
            attach.click()
            expect(ordinary.get_by_role("img", name="열쇠 QR", exact=True)).to_be_visible()
            expect(ordinary.locator("#team-sheets svg[data-part]").first).to_be_visible()
            assert address not in ordinary.content()
            protected = ordinary.pdf(prefer_css_page_size=True)
            assert len(re.findall(rb"/Type\s*/Page\b", protected)) >= 3
            print("PC 관리자·팀 설정, QR 인쇄, 개인폰 첫 설정, 오프라인 종이 QR 취소·재수신 통과")
        finally:
            browser.close()


if __name__ == "__main__":
    main()
