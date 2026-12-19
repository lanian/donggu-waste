"""미등록 개인폰이 PC 화면의 두 QR을 실제로 판독하고 오프라인에서 다시 조회한다."""
import base64
import json
import os

from playwright.sync_api import expect, sync_playwright

from test_dong_work_e2e import api
from support.servers import PIN, ROOT, mobile_server, pc_server


def send_camera_image(phone, image):
    src = "data:image/png;base64," + base64.b64encode(image).decode("ascii")
    phone.evaluate("""async src => {
        const img = new Image(); img.src = src; await img.decode();
        const ctx = window.cameraCanvas.getContext('2d');
        ctx.fillStyle = '#fff'; ctx.fillRect(0, 0, 820, 820);
        ctx.imageSmoothingEnabled = false; ctx.drawImage(img, 30, 30, 760, 760);
    }""", src)


def read_screen_frames(phone, dialog):
    qr = dialog.get_by_role("img", name="목록 QR", exact=True)
    total = int(dialog.get_by_label("현재 QR 번호").inner_text().split("/")[1])
    for number in range(1, total + 1):
        send_camera_image(phone, qr.screenshot())
        if number < total:
            expect(phone.get_by_text(f"목록 QR {number} / {total}", exact=True)).to_be_visible()
            dialog.get_by_role("button", name="다음 QR").click()


def open_scanner(phone, pwa, *, deny_first=False, camera_size=(820, 820)):
    phone.goto(pwa)
    phone.get_by_placeholder("숫자 6자리 이상").fill(PIN)
    phone.get_by_placeholder("한 번 더", exact=True).fill(PIN)
    phone.get_by_role("button", name="PIN 설정", exact=True).click()
    phone.get_by_role("button", name="수거팀으로 시작", exact=True).click()
    entry = phone.get_by_role("button", name="배차 QR로 업무 시작", exact=True)
    expect(entry).to_be_visible()
    install_camera(phone, deny_first, size=camera_size)
    entry.click()
    expect(phone).to_have_url(pwa + "#/guest-list")
    steps = phone.get_by_role("list", name="배차 QR 읽는 순서")
    expect(steps.locator('[aria-current="step"]')).to_contain_text("열쇠 QR")
    expect(steps).to_contain_text("목록 QR")
    if deny_first:
        expect(phone.get_by_text("카메라 권한을 허용해 주세요.", exact=False)).to_be_in_viewport()
        phone.get_by_role("button", name="카메라 다시 열기").click()
    expect(phone.locator("video")).to_have_js_property("paused", False)
    assert phone.evaluate("window.cameraStarts") == (2 if deny_first else 1)


def install_camera(phone, deny_first=False, *, size=(820, 820)):
    phone.evaluate("""([denyFirst, width, height]) => {
        const canvas = document.createElement('canvas'); canvas.width = width; canvas.height = height;
        window.cameraCanvas = canvas;
        window.cameraStarts = 0;
        navigator.mediaDevices.getUserMedia = async () => {
            window.cameraStarts++;
            if (denyFirst && window.cameraStarts === 1) throw new DOMException('denied', 'NotAllowedError');
            const stream = canvas.captureStream(15);
            const track = stream.getVideoTracks()[0];
            const redraw = () => {
                if (track.readyState === 'ended') return;
                canvas.getContext('2d').fillRect(0, 0, 1, 1);
                setTimeout(redraw, 100);
            };
            redraw(); return stream;
        };
    }""", [deny_first, *size])


def read_dense_legacy_frame(browser, pwa):
    # 0.14.53에서 발급한 700바이트 조각이 카메라 중앙의 일부만 차지하는 경우.
    with browser.new_context() as mobile:
        phone = mobile.new_page()
        open_scanner(phone, pwa, camera_size=(1920, 1080))
        phone.evaluate("""async () => {
            const { default: qrcode } = await import('./vendor/qrcode.mjs');
            const { splitFrames } = await import('./proto.js');
            const id = new Uint8Array(16);
            const data = Uint8Array.from({length: 701}, (_, i) => (197*i + 123*(i>>3)) % 256);
            const frames = splitFrames(data, id, 700);
            function show(value, mode) {
                const qr = qrcode(0, 'M'); qr.addData(value, mode); qr.make();
                const source = document.createElement('canvas');
                source.width = source.height = (qr.getModuleCount() + 8) * 5;
                const ctx = source.getContext('2d');
                ctx.fillStyle = 'white'; ctx.fillRect(0, 0, source.width, source.height);
                ctx.translate(20, 20); qr.renderTo2dContext(ctx, 5);
                const camera = window.cameraCanvas, view = camera.getContext('2d');
                view.fillStyle = 'white'; view.fillRect(0, 0, camera.width, camera.height);
                view.imageSmoothingQuality = 'high';
                view.drawImage(source, (camera.width - 226)/2, (camera.height - 226)/2, 226, 226);
            }
            window.showLegacyFrame = () => show('DGV1.' + frames[0], 'Alphanumeric');
            show('DGVIEW1:' + '0'.repeat(32) + ':' + 'A'.repeat(43), 'Byte');
        }""")
        expect(phone.get_by_text("열쇠 읽음", exact=True)).to_be_visible()
        phone.evaluate("showLegacyFrame()")
        expect(phone.get_by_text("목록 QR 1 / 2", exact=True)).to_be_visible(timeout=6500)
        expect(phone.get_by_text("2번 목록 QR", exact=False)).to_contain_text("자동 재생")
        phone.get_by_role("button", name="촬영 취소").click()
        expect(phone.locator("video")).to_have_count(0)


def cancel_during_permission_prompt(phone):
    start = phone.get_by_role("button", name="배차 QR로 업무 시작", exact=True)
    cancel = phone.get_by_role("button", name="촬영 취소", exact=True)
    phone.evaluate("""() => {
        const media = navigator.mediaDevices;
        const normal = media.getUserMedia.bind(media);
        window.promptOpened = new Promise(ready => {
            media.getUserMedia = () => {
                media.getUserMedia = normal;
                return new Promise((resolve, reject) => {
                    window.denyOldPrompt = () => reject(new DOMException('denied', 'NotAllowedError'));
                    ready();
                });
            };
        });
    }""")
    start.click()
    phone.evaluate("window.promptOpened")
    cancel.click()
    start.click()
    expect(phone.locator("video")).to_have_js_property("paused", False)
    phone.evaluate("window.newTrack = document.querySelector('video').srcObject.getVideoTracks()[0]")
    phone.evaluate("denyOldPrompt()")
    cancel.click()
    expect(start).to_be_visible()
    assert phone.evaluate("newTrack.readyState") == "ended"


def assign_visit(pc, office, *, dong=""):
    api(pc, office, "setup", {"username": "guest_fixture", "display_name": "가상 담당자",
                              "password": "guest-list-fixture-password"})
    day = api(pc, office, "bootstrap")["today"]
    crew = api(pc, office, "crews", {"name": "가상 방문팀", "capacity_m3": 12})["id"]
    return add_visit(pc, office, day, crew, dong=dong)


def add_visit(pc, office, day, crew, *, dong=""):
    fee = next(r for r in json.loads((ROOT / "data/fee_table.json").read_text(encoding="utf8"))["rows"]
               if r["status"] == "CONFIRMED" and r["price"] > 0)
    address = "가상구 시험로 123"
    req = api(pc, office, "requests", {"name": "가상 비공개 신청인", "address": address,
        "phone": "01000001234", "memo": "시험용 비공개 메모", "planned_date": day, "dong": dong,
        "lat": 35.146, "lon": 126.922, "items": [{"fee_rate_id": fee["id"], "qty": 3}]})
    api(pc, office, "assign", {"date": day, "plan": {crew: [{"request_id": req["id"]}]}})
    return day, crew, req, fee, address


def main():
    with mobile_server() as pwa, pc_server() as office, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("CHROME") or pw.chromium.executable_path)
        phone_ctx = browser.new_context(viewport={"width": 360, "height": 640})
        pc = browser.new_context()
        try:
            read_dense_legacy_frame(browser, pwa)
            phone = phone_ctx.new_page()
            open_scanner(phone, pwa, deny_first=True)
            phone.evaluate("window.firstTrack = document.querySelector('video').srcObject.getVideoTracks()[0]")
            cancel = phone.get_by_role("button", name="촬영 취소", exact=True)
            expect(cancel).to_be_in_viewport(ratio=1)
            cancel.click()
            expect(phone).to_have_url(pwa + "#/home")
            assert phone.evaluate("firstTrack.readyState") == "ended"
            phone.goto(pwa + "#/guest-list")
            expect(phone.get_by_role("button", name="배차 QR 읽기", exact=True)).to_be_visible()
            assert phone.evaluate("window.cameraStarts") == 2
            phone.goto(pwa + "#/home")
            cancel_during_permission_prompt(phone)
            phone.get_by_role("button", name="배차 QR로 업무 시작", exact=True).click()
            expect(phone.locator("video")).to_have_js_property("paused", False)

            day, crew, req, fee, address = assign_visit(pc, office)
            neighbor_address = "가상구 시험로 125"
            neighbor = api(pc, office, "requests", {"name": "가상 주변 신청인", "address": neighbor_address,
                "phone": "01000001234", "planned_date": day, "lat": 35.147, "lon": 126.922,
                "items": [{"fee_rate_id": fee["id"], "qty": 1}]})
            api(pc, office, "assign", {"date": day, "plan": {crew: [{"request_id": req["id"]}, {"request_id": neighbor["id"]}]}})
            desk = pc.new_page()
            desk.goto(office + "#/send?date=" + day)
            desk.get_by_role("button", name="미등록폰 조회용 QR", exact=True).click()
            dialog = desk.get_by_role("dialog")
            qr = dialog.get_by_role("img", name="열쇠 QR", exact=True)
            expect(qr).to_be_visible()
            send_camera_image(phone, qr.screenshot())
            expect(phone.get_by_text("목록 QR을 비추세요", exact=False).first).to_be_visible(timeout=15000)
            key_read = phone.get_by_text("열쇠 읽음", exact=True)
            expect(key_read).to_be_in_viewport(ratio=1)
            steps = phone.get_by_role("list", name="배차 QR 읽는 순서")
            expect(steps.locator('[aria-current="step"]')).to_contain_text("목록 QR")
            expect(phone.get_by_role("button", name="촬영 취소", exact=True)).to_be_in_viewport(ratio=1)
            assert key_read.evaluate("el => parseFloat(getComputedStyle(el).fontSize)") >= 24
            expect(phone.get_by_text("PC에서 [목록 QR 표시]를 누르세요.", exact=True)).to_be_in_viewport(ratio=1)
            desk.get_by_role("button", name="목록 QR 표시", exact=True).click()
            qr = dialog.get_by_role("img", name="목록 QR", exact=True)
            expect(qr).to_be_visible()
            phone.wait_for_function("navigator.serviceWorker.controller !== null")
            phone_ctx.set_offline(True)
            read_screen_frames(phone, dialog)
            expect(phone.get_by_text(address, exact=False).first).to_be_visible(timeout=20000)
            first_address = phone.get_by_role('button', name='1번 · ' + address, exact=True)
            first_address.click()
            nearby = phone.locator('li.card').filter(has=phone.get_by_role('heading', name='1번 · ' + address)).locator('details')
            nearby.locator('summary').click()
            expect(nearby).to_contain_text('111m')
            expect(nearby).to_contain_text(neighbor_address)
            phone.goto(pwa + "#/home")
            phone.get_by_role("button", name="받은 배차 목록 열기", exact=True).click()
            expect(phone.get_by_text(address, exact=False).first).to_be_visible()
            expect(phone.locator("video")).to_have_count(0)
            assert phone.evaluate("window.cameraStarts") == 4
            first_address.click()
            assert fee["name"] in phone.locator("main").inner_text()
            for private in ("가상 비공개 신청인", "01000001234", "시험용 비공개 메모"):
                assert private not in phone.locator("main").inner_text()
            assert not api(pc, office, "batches?date=" + day)[0]["bundles"]
            assert phone.evaluate("""async () => {
                const C = await import('./core.js'), S = await import('./store.js');
                return !await S.getRaw('device') && !await S.getRaw('pc') &&
                       !C.st.daylist && !C.st.events.length && !C.st.lastReceipt;
            }""")
            phone.reload()
            expect(phone.get_by_text(address)).to_have_count(0)
            phone.get_by_label("PIN", exact=True).fill(PIN)
            phone.get_by_role("button", name="잠금 해제").click()
            if phone.url.endswith("#/home"):
                phone.get_by_role("button", name="받은 배차 목록 열기", exact=True).click()
            expect(phone.get_by_text(address, exact=False).first).to_be_visible()
            saved = phone.evaluate("import('./store.js').then(S => S.getSecure('guestList'))")
            phone.get_by_role("button", name="목록 지우기", exact=True).click()
            confirm = phone.get_by_role("dialog")
            confirm.get_by_role("button", name="취소", exact=True).click()
            expect(phone.get_by_text(address, exact=False).first).to_be_visible()
            phone.get_by_role("button", name="목록 지우기", exact=True).click()
            confirm.get_by_role("button", name="지우기", exact=False).click()
            expect(phone.get_by_text(address, exact=False)).to_have_count(0)
            assert phone.evaluate("import('./store.js').then(S => S.getSecure('guestList'))") is None

            # 같은 기기에서 수거일이 지난 뒤 앱을 잠금 해제하는 경우.
            phone.evaluate("""async saved => {
                const C = await import('./core.js'), S = await import('./store.js');
                await S.putSecure('guestList', { ...saved, work_date: C.todayKST(-1) });
                location.hash = '#/home'; await C.lockNow();
            }""", saved)
            phone.get_by_label("PIN", exact=True).fill(PIN)
            phone.get_by_role("button", name="잠금 해제").click()
            expect(phone.get_by_role("button", name="배차 QR로 업무 시작", exact=True)).to_be_visible()
            assert phone.evaluate("import('./store.js').then(S => S.getSecure('guestList'))") is None
            print("미등록폰 PC QR 판독, 비공개 필드 제외, 등록·업무 기록 분리, 오프라인 재열람, 삭제·만료 통과")
        finally:
            pc.close()
            phone_ctx.close()
            browser.close()


if __name__ == "__main__":
    main()
