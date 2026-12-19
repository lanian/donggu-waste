"""새 개인폰에서 받은 팀 배차로 일한 뒤 담당자가 결과 파일을 읽어 반영한다."""
import os
from datetime import date, datetime, timedelta
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import expect, sync_playwright
from PIL import Image

from local_intake_flow_checks import check_local_intake_roundtrip
from test_dong_work_e2e import api
from test_guest_list_workflow import add_visit, assign_visit, open_scanner, read_screen_frames, send_camera_image
from support.servers import mobile_server, pc_server


def check_previous_day(browser, pc, office, site, day):
    yesterday = (date.fromisoformat(day) - timedelta(days=1)).isoformat()
    crew = api(pc, office, "crews", {"name": "가상 전일팀", "capacity_m3": 12})["id"]
    _, _, request, _, _ = add_visit(pc, office, yesterday, crew, dong="충장동")
    mobile = browser.new_context(viewport={"width": 360, "height": 640})
    phone = mobile.new_page()
    desk = pc.new_page()
    try:
        open_scanner(phone, site)
        desk.goto(office + "#/send?date=" + yesterday)
        desk.get_by_role("button", name="전일 수거 결과 QR", exact=True).click()
        dialog = desk.get_by_role("dialog", name="전일 수거 결과 QR")
        expect(dialog).to_contain_text(yesterday)
        send_camera_image(phone, dialog.get_by_role("img", name="열쇠 QR").screenshot())
        expect(phone.get_by_text("열쇠 읽음", exact=True)).to_be_visible()
        dialog.get_by_role("button", name="목록 QR 표시").click()
        phone.wait_for_function("!!navigator.serviceWorker.controller")
        mobile.set_offline(True)
        read_screen_frames(phone, dialog)
        expect(phone.get_by_text("전일 수거 결과 입력", exact=False)).to_be_visible()
        expect(phone.get_by_role("button", name="현장 접수 추가")).to_have_count(0)
        expect(phone.get_by_role("button", name="하차 기록 추가")).to_have_count(0)
        phone.get_by_role("button", name="1번 수거 결과 기록", exact=True).click()
        expect(phone.get_by_text("실제 수거일 " + yesterday, exact=True)).to_be_visible()
        phone.get_by_label("변동·미수거 사유").fill("합성 전일 미수거")
        phone.get_by_role("button", name="수거 결과 저장", exact=True).click()
        expect(phone.get_by_role("list", name="방문 순서").get_by_text("미수거", exact=True)).to_be_visible()
        expect(phone.get_by_role("button", name="결과 파일 저장", exact=True)).to_be_visible()
        dialog.get_by_role("button", name="닫기", exact=True).click()
        desk.get_by_text("미수거 접수 일정 옮기기", exact=True).click()
        desk.get_by_role("button", name="1번 수거 일정 변경", exact=True).click()
        move = desk.get_by_role("dialog", name="미수거 접수 일정 옮기기")
        expect(move.get_by_label("새 수거 예정일")).to_have_value(day)
        move.get_by_role("button", name="일정 옮기기", exact=True).click()
        expect(desk.get_by_role("button", name="전일 수거 결과 QR", exact=True)).to_have_count(0)
        assert api(pc, office, "requests/" + request["id"])["planned_date"] == day
        desk.goto(office + "#/dispatch?date=" + day)
        expect(desk.get_by_label("수거일", exact=True)).to_have_value(day)
        tomorrow = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
        phone.clock.set_fixed_time(datetime.fromisoformat(tomorrow + "T08:00:00+09:00"))
        phone.get_by_role("button", name="← 목록", exact=True).click()
        phone.get_by_role("button", name="현장 기록 이어보기", exact=True).click()
        expect(phone.get_by_role("list", name="방문 순서")).to_have_count(0)
        expect(phone.get_by_role("button", name="결과 파일 저장", exact=True)).to_be_visible()
    finally:
        mobile.close()
        desk.close()


def main():
    with pc_server() as office, mobile_server() as site, sync_playwright() as pw, TemporaryDirectory() as tmp:
        browser = pw.chromium.launch(executable_path=os.getenv("CHROME") or pw.chromium.executable_path)
        try:
            pc = browser.new_context()
            mobile = browser.new_context(viewport={"width": 360, "height": 640})
            phone = mobile.new_page()
            open_scanner(phone, site)
            day, _, request, fee, _ = assign_visit(pc, office, dong="충장동")
            dong = next(d for d in api(pc, office, "bootstrap")["dongs"] if d["name"] == "충장동")
            api(pc, office, "numbered-labels/receive", {"start": "00101", "end": "00103", "dong_id": dong["id"], "received_on": day})
            desk = pc.new_page()
            desk.goto(office + "#/send?date=" + day)
            desk.get_by_role("button", name="현장 업무 QR", exact=True).click()
            dlg = desk.get_by_role("dialog", name="현장 업무 QR")
            send_camera_image(phone, dlg.get_by_role("img", name="열쇠 QR").screenshot())
            expect(phone.get_by_text("열쇠 읽음", exact=True)).to_be_visible()
            dlg.get_by_role("button", name="목록 QR 표시").click()
            phone.wait_for_function("!!navigator.serviceWorker.controller")
            mobile.set_offline(True)
            read_screen_frames(phone, dlg)
            phone.get_by_role("button", name="1번 수거 결과 기록").click()
            item_name = " · ".join(filter(None, [fee["name"], fee.get("spec")]))
            phone.get_by_label(item_name + " 수거 수량", exact=True).fill("2")
            phone.get_by_role("button", name="현장 품목 추가").click()
            phone.get_by_label("품목명", exact=True).fill("가상 추가 탁자")
            phone.get_by_label("품목 수량", exact=True).fill("2")
            phone.get_by_role("checkbox", name="실물 배출표 확인 · 이번 수거 3장").check()
            phone.get_by_role("button", name="모두 미수거").click()
            expect(phone.get_by_label("추가 품목 수거 수량")).to_have_value("0")
            expect(phone.get_by_role("checkbox", name="실물 배출표 확인 · 이번 수거 0장")).to_be_disabled()
            phone.get_by_role("button", name="모두 수거", exact=True).click()
            expect(phone.get_by_label("추가 품목 수거 수량")).to_have_value("2")
            expect(phone.get_by_role("checkbox", name="실물 배출표 확인 · 이번 수거 5장")).to_be_enabled()
            expect(phone.get_by_role("checkbox", name="실물 배출표 확인 · 이번 수거 5장")).not_to_be_checked()
            phone.locator("fieldset.pickup-item").get_by_role("button", name="수거 수량 줄이기", exact=True).click()
            expect(phone.get_by_label(item_name + " 수거 수량", exact=True)).to_have_value("2")
            expect(phone.get_by_label("추가 품목 수거 수량")).to_have_value("2")
            phone.locator("fieldset.pickup-added-item").get_by_role("button", name="수거 수량 줄이기", exact=True).click()
            expect(phone.get_by_label("추가 품목 수거 수량")).to_have_value("1")
            phone.get_by_role("button", name="전·후 사진 보기", exact=True).click()
            expect(phone.get_by_role("button", name="수거 전 사진 첨부", exact=True)).to_be_focused()
            for phase, picture in [("전", Image.effect_noise((2400, 1800), 110)), ("후", Image.new("RGB", (80, 60), "blue"))]:
                buf = BytesIO()
                picture.save(buf, "JPEG", quality=90)
                upload = phone.get_by_label(f"수거 {phase} 사진 첨부", exact=True)
                preview = phone.get_by_role("img", name=f"수거 {phase} 사진")
                image_file = {"name": "현장.jpg", "mimeType": "image/jpeg", "buffer": buf.getvalue()}
                upload.set_input_files(image_file)
                expect(preview).to_be_visible()
                if phase == "전":
                    original = preview.get_attribute("src")
                    upload.set_input_files({"name": "손상.jpg", "mimeType": "image/jpeg", "buffer": b"broken"})
                    expect(phone.get_by_role("alert").filter(has_text="사진 첨부를 완료하지 못했습니다")).to_be_visible()
                    assert preview.get_attribute("src") == original
                    phone.get_by_role("button", name="수거 전 사진 삭제").click()
                    expect(preview).to_have_count(0)
                    upload.set_input_files(image_file)
                    expect(preview).to_be_visible()
            phone.get_by_role("button", name="배차로 돌아가기").click()
            visits = phone.get_by_role("list", name="방문 순서")
            expect(visits.get_by_text("작성 중", exact=True)).to_be_visible()
            visits.get_by_role("button", name="1번 수거 결과 이어쓰기").click()
            expect(phone.get_by_role("img", name="수거 전 사진")).to_be_visible()
            expect(phone.get_by_role("img", name="수거 후 사진")).to_be_visible()
            # 사진 변환 중 화면을 바꿔도, 선택한 방문의 초안에 교체 사진을 저장한다.
            phone.evaluate("""() => {
                const decode = window.createImageBitmap.bind(window);
                window.createImageBitmap = (...args) => new Promise(resolve => {
                    window.finishPhoto = () => { window.createImageBitmap = decode; resolve(decode(...args)); };
                });
            }""")
            replacement = BytesIO()
            Image.new("RGB", (64, 48), "green").save(replacement, "PNG")
            phone.get_by_label("수거 후 사진 첨부", exact=True).set_input_files(
                {"name": "교체.png", "mimeType": "image/png", "buffer": replacement.getvalue()})
            phone.evaluate("location.hash = '#/settings'")
            phone.evaluate("window.finishPhoto()")
            phone.wait_for_function("!document.querySelector('.guest-work-form')")
            phone.evaluate("location.hash = '#/guest-list'")
            phone.get_by_role("button", name="입력 중인 1번 수거 결과 이어쓰기", exact=True).click()
            phone.wait_for_function("""() => document.querySelector('img[alt="수거 후 사진"]')?.naturalWidth === 64""",
                                    timeout=5000)
            phone.get_by_label("변동·미수거 사유").fill("수거지에 두 개 배출")
            phone.get_by_role("button", name="수량 변경", exact=True).click()
            phone.get_by_role("checkbox", name="실물 배출표 확인 · 이번 수거 3장").check()
            phone.get_by_role("button", name="수거 결과 저장").click()
            phone.get_by_role("button", name="1번 수거 결과 수정").click()
            expect(phone.get_by_role("img", name="수거 전 사진")).to_be_visible()
            expect(phone.get_by_role("img", name="수거 후 사진")).to_be_visible()
            phone.get_by_role("button", name="수거 결과 저장").click()
            phone.get_by_role("button", name="현장 기록 보기", exact=True).click()
            visit = phone.locator("details.record-collection")
            visit.locator("summary").click()
            visit.get_by_role("button", name="수거 후 사진 보기").click()
            viewer = phone.get_by_role("dialog", name="현장 사진 크게 보기")
            expect(viewer.get_by_role("img")).to_be_visible()
            assert viewer.get_by_role("img").evaluate("(img) => img.naturalWidth") == 64
            viewer.get_by_role("button", name="사진 닫기").click()
            visit.get_by_role("button", name="1번 수거 결과 수정").click()
            reason = phone.get_by_label("변동·미수거 사유")
            reason.fill(reason.input_value() + " · 기록 상세에서 확인")
            phone.get_by_role("button", name="수거 결과 저장").click()
            expect(visit.locator("summary")).to_be_focused()
            phone.get_by_role("button", name="← 배차 목록", exact=True).click()
            phone.get_by_role("button", name="현장 접수 추가").click()
            for label, value in [("신청인", "가상 현장"), ("연락처", "01000001234"), ("배출 주소", "가상로 77"),
                                 ("행정동", "지산1동"), ("품목명", "가상 추가 의자")]:
                phone.get_by_label(label, exact=True).fill(value)
            phone.get_by_role("button", name="현장 접수 저장").click()
            for weight in ("20", "25"):
                phone.get_by_role("button", name="하차 기록 추가").click()
                phone.get_by_label("하차지").fill("가상 반입지")
                phone.get_by_label("하차 중량(kg)").fill(weight)
                phone.get_by_role("button", name="하차 기록 저장").click()
            phone.get_by_role("button", name="← 목록", exact=True).click()
            phone.get_by_role("link", name="보내기", exact=True).click()
            expect(phone.get_by_text("저장 4건 · 파일에 담은 기록 0건 · PC 반영 확인 0건", exact=True)).to_be_visible()
            with phone.expect_download() as event:
                phone.get_by_role("button", name="결과 파일 저장").click()
            expect(phone.get_by_text("저장 4건 · 파일에 담은 기록 4건 · PC 반영 확인 0건", exact=True)).to_be_visible()
            file = Path(tmp) / "현장결과.dgwork"
            event.value.save_as(file)
            assert "가상로" not in file.read_text("utf8")
            assert phone.evaluate("async () => { const s=await import('./store.js'); return !await s.getRaw('device') && !await s.getRaw('pc'); }")
            desk.goto(office + "#/results")
            review = desk.get_by_role("region", name="현장 업무 결과 확인")
            picker = review.get_by_label("현장 업무 결과 파일")
            picker.set_input_files(file)
            confirm = review.get_by_role("button", name="확인한 결과 반영")
            expect(confirm).to_be_visible()
            expect(review).to_contain_text("반영 예정 4건")
            expect(review).to_contain_text("가상 추가 탁자")
            expect(review).to_contain_text("수거지에 두 개 배출")
            expect(review).to_contain_text("수량 변경")
            expect(review).to_contain_text("기록 상세에서 확인")
            expect(review).to_contain_text("수거 전 1장 · 수거 후 1장")
            detail = "requests/" + request["id"]
            assert api(pc, office, detail)["status"] != "PARTIAL"
            assert api(pc, office, detail)["photos"] == []
            review.get_by_role("button", name="취소").click()
            picker.set_input_files(file)
            confirm.click()
            expect(review).to_contain_text("반영 4건 · 이미 반영 0건")
            applied = api(pc, office, detail)
            assert applied["status"] == "PARTIAL"
            quantities = {line["name"]: (line["confirmed"], line["previous"], line["remaining"])
                          for line in applied["collection"]["lines"]}
            assert quantities == {fee["name"]: (3, 2, 1), "가상 추가 탁자": (2, 1, 1)}
            photos = applied["photos"]
            assert sorted(p["phase"] for p in photos) == ["AFTER", "BEFORE"]
            for photo in photos:
                image = pc.request.get(office + "api/photo/" + photo["photo_id"], headers={"X-DG-CSRF": "1"})
                assert image.ok and image.body().startswith(b"\xff\xd8\xff") and len(image.body()) <= 240 * 1024
                size = Image.open(BytesIO(image.body())).size
                if photo["phase"] == "BEFORE":
                    assert 320 <= size[0] <= 1280 and size[0] * 3 == size[1] * 4
                else:
                    assert size == (64, 48)
            receipt = pc.new_page()
            receipt.goto(office + "#/request/" + request["id"])
            receipt.wait_for_function("""() => {
                const photos = [...document.querySelectorAll('figure.ph img')];
                return photos.length === 2 && photos.some(image => image.naturalWidth === 64)
                    && photos.some(image => image.naturalWidth >= 320);
            }""")
            receipt.close()
            picker.set_input_files(file)
            expect(review).to_contain_text("반영 예정 0건")
            expect(confirm).to_have_count(0)
            expect(phone.get_by_role("button", name="반영한 기록 정리")).to_have_count(0)
            phone.get_by_role("button", name="PC 반영 확인 QR 읽기").click()
            send_camera_image(phone, review.get_by_role("img", name="PC 반영 확인 QR").screenshot())
            cleanup = phone.get_by_role("button", name="반영한 기록 정리")
            expect(cleanup).to_be_visible()
            expect(phone.get_by_text("저장 4건 · 파일에 담은 기록 4건 · PC 반영 확인 4건", exact=True)).to_be_visible()
            cleanup.click()
            phone.get_by_role("button", name="반영 확인 후 정리").click()
            expect(phone.get_by_text("PC 반영 확인 후 정리 완료 4건", exact=True)).to_be_visible()
            expect(phone.get_by_text("저장 0건 · 파일에 담은 기록 0건 · PC 반영 확인 0건", exact=True)).to_have_count(0)
            expect(phone.get_by_role("button", name="결과 파일 저장")).to_have_count(0)
            expect(phone.get_by_role("button", name="결과 파일 공유")).to_have_count(0)
            expect(phone.get_by_role("button", name="PC 반영 확인 QR 읽기")).to_have_count(0)
            print("기기 등록 없는 QR 수신·추가 품목 일괄 수거/미수거·오프라인 전후 사진·PC 접수 상세 이미지·재전송·반영 확인 통과")
            check_previous_day(browser, pc, office, site, day)
            print("전일 전용 QR 오프라인 결과 저장과 PC에서 오늘 수거 일정으로 이동 통과")
            check_local_intake_roundtrip(browser, pc, office, site, Path(tmp))
        finally:
            browser.close()


if __name__ == "__main__":
    main()
