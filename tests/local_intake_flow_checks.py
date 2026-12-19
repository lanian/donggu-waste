"""개인 수거폰에서 배차 없이 작성한 접수를 업무 PC로 옮기는 브라우저 회귀."""
import os
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import expect, sync_playwright

from test_dong_work_e2e import api
from test_local_intake_file import PASSWORD, read_file
from support.servers import PIN, mobile_server, pc_server, unlock


KST = timezone(timedelta(hours=9))
CASES = [
    {"신청인": "가상 무배차 첫접수", "연락처": "01000006401", "배출 주소": "가상 검증로 641",
     "행정동": "지산1동", "품목명": "가상 첫 탁자"},
    {"신청인": "가상 무배차 두번째", "연락처": "01000006402", "배출 주소": "가상 검증로 642",
     "행정동": "지산1동", "품목명": "가상 둘째 의자"},
]


def open_intake(phone):
    phone.get_by_role("region", name="자주 쓰는 기능").get_by_role(
        "button", name="현장 접수 추가", exact=True).click()
    expect(phone.get_by_label("신청인", exact=True)).to_be_visible()


def lock_and_reopen_home(phone, site):
    phone.evaluate("async () => { const {lockNow} = await import('./core.js'); await lockNow(); }")
    phone.goto(site + "#/home")
    phone.reload()
    expect(phone.get_by_placeholder("PIN", exact=True)).to_be_visible()
    expect(phone.get_by_label("신청인", exact=True)).to_be_hidden()
    unlock(phone)


def save_file(phone, dest):
    phone.get_by_label("파일 비밀번호", exact=True).fill(PASSWORD)
    phone.get_by_label("파일 비밀번호 확인", exact=True).fill(PASSWORD)
    with phone.expect_download() as event:
        phone.get_by_role("button", name="현장 접수 파일 저장", exact=True).click()
    download = event.value
    assert download.suggested_filename.endswith(".dgintake"), download.suggested_filename
    download.save_as(dest)
    expect(phone.get_by_role("button", name="PC 반영한 접수 정리", exact=True)).to_be_visible()
    return read_file(download)


def import_from_pc(pc, office, file, repeat_file, entries):
    before = api(pc, office, "field-intakes")
    before_ids = {row["id"] for row in before}
    ids = {entry["id"] for entry in entries}
    assert not ids & before_ids
    with pc.new_page() as desk:
        desk.goto(office + "#/results")
        panel = desk.get_by_role("region", name="배차 없는 현장 접수 가져오기")
        picker = panel.get_by_label("현장 접수 파일", exact=True)
        password = panel.get_by_label("파일 비밀번호", exact=True)
        preview = panel.get_by_role("button", name="미리보기", exact=True)
        confirm = panel.get_by_role("button", name="확인한 접수 반영", exact=True)
        url = office + "api/import/field-intakes"
        picker.set_input_files(file)
        password.fill(PASSWORD + "-wrong")
        with desk.expect_response(url + "?preview=1") as result:
            preview.click()
        assert not result.value.ok
        expect(panel).to_contain_text("파일 비밀번호가 틀렸거나 파일이 손상되었습니다.")
        expect(confirm).to_be_hidden()
        assert {row["id"] for row in api(pc, office, "field-intakes")} == before_ids

        password.fill(PASSWORD)
        with desk.expect_response(url + "?preview=1") as result:
            preview.click()
        proposed = result.value.json()
        assert result.value.ok and (proposed["new"], proposed["already"]) == (2, 0), proposed
        for entry in entries:
            expect(panel).to_contain_text(entry["name"])
        assert {row["id"] for row in api(pc, office, "field-intakes")} == before_ids
        with desk.expect_response(url) as result:
            confirm.click()
        assert result.value.ok and result.value.json()["added"] == 2, result.value.text()
        for source, entry in zip(CASES, entries, strict=True):
            row = api(pc, office, "requests/" + entry["id"])
            assert row["channel"] == "현장" and row["status"] == "RECEIVED" and not row["active_crew_id"]
            assert row["origin_device"] and not row["field_checked_at"] and row["receipt_no"]
            assert row["name"] == source["신청인"] and row["address"] == source["배출 주소"] and row["dong"] == source["행정동"]
            assert row["phone"].replace("-", "") == source["연락처"]
            assert [line["name"] for line in row["items"]] == [source["품목명"]]
            assert datetime.fromisoformat(row["received_at"]) == datetime.fromisoformat(entry["received_at"])
        assert {row["id"] for row in api(pc, office, "field-intakes")} == before_ids | ids

        picker.set_input_files(repeat_file)
        password.fill(PASSWORD)
        with desk.expect_response(url + "?preview=1") as result:
            preview.click()
        duplicate = result.value.json()
        assert result.value.ok and (duplicate["new"], duplicate["already"]) == (0, 2), duplicate
        expect(panel).to_contain_text("파일의 모든 접수가 이미 PC에 있습니다.")
        expect(confirm).to_be_hidden()
        assert {row["id"] for row in api(pc, office, "field-intakes")} == before_ids | ids


def check_local_intake_roundtrip(browser, pc, office, site, tmp):
    today = date.fromisoformat(api(pc, office, "bootstrap")["today"])
    yesterday = today - timedelta(days=1)
    with browser.new_context(viewport={"width": 360, "height": 740}, timezone_id="Asia/Seoul") as mobile:
        mobile.add_init_script("""navigator.mediaDevices.getUserMedia = async () => {
            sessionStorage.setItem('testCameraRequested', 'yes');
            throw new Error('카메라 접근이 필요 없는 현장 접수');
        };""")
        phone = mobile.new_page()
        captured = [datetime.combine(yesterday, time(hour, 20), KST) for hour in (10, 12)]
        phone.clock.set_fixed_time(captured[0])
        phone.goto(site)
        phone.evaluate("""async () => {
            await navigator.serviceWorker.ready;
            if (!navigator.serviceWorker.controller)
                await new Promise(resolve => navigator.serviceWorker.addEventListener('controllerchange', resolve, {once:true}));
        }""")
        mobile.set_offline(True)
        phone.get_by_placeholder("숫자 6자리 이상").fill(PIN)
        phone.get_by_placeholder("한 번 더", exact=True).fill(PIN)
        phone.get_by_role("button", name="PIN 설정", exact=True).click()
        phone.get_by_role("button", name="수거팀으로 시작", exact=True).click()
        for index, source in enumerate(CASES):
            phone.clock.set_fixed_time(captured[index])
            open_intake(phone)
            for label, value in source.items():
                phone.get_by_label(label, exact=True).fill(value)
            if index == 0:
                lock_and_reopen_home(phone, site)
                phone.get_by_role("button", name="현장 기록 이어보기", exact=True).click()
                for label, value in source.items():
                    expect(phone.get_by_label(label, exact=True)).to_have_value(value)
            phone.get_by_role("button", name="현장 접수 저장", exact=True).click()
            expect(phone.get_by_label("신청인", exact=True)).to_be_hidden()
            phone.goto(site + "#/home")

        # 같은 날짜의 미완성 접수를 남겨도 전날 완료된 두 접수만 파일에 담겨야 한다.
        open_intake(phone)
        draft_name = "가상 미완성 초안"
        phone.get_by_label("신청인", exact=True).fill(draft_name)
        lock_and_reopen_home(phone, site)
        phone.clock.set_fixed_time(datetime.combine(today, time(9), KST))
        phone.get_by_role("link", name="보내기", exact=True).click()
        expect(phone.get_by_role("dialog")).to_have_count(0)
        assert phone.evaluate("""async () => {
            const store = await import('./store.js');
            return !navigator.onLine && sessionStorage.getItem('testCameraRequested') === null &&
                !await store.getRaw('device') && !await store.getRaw('pc') && !await store.getSecure('guestList');
        }""")
        file, repeat_file = tmp / "offline-intake.dgintake", tmp / "offline-intake-again.dgintake"
        payload = save_file(phone, file)
        assert payload["format"] == "dg.field-intake/1" and payload["work_date"] == yesterday.isoformat()
        entries = payload["entries"]
        assert [entry["name"] for entry in entries] == [source["신청인"] for source in CASES]
        assert len({entry["id"] for entry in entries}) == len(CASES)
        assert all(entry["kind"] == "intake" for entry in entries)
        assert [datetime.fromisoformat(entry["received_at"]) for entry in entries] == captured
        assert draft_name not in str(payload)
        raw = file.read_bytes()
        for source in CASES:
            assert all(source[field].encode() not in raw for field in ("신청인", "연락처", "배출 주소"))
        repeated = save_file(phone, repeat_file)
        assert repeated == payload and repeat_file.read_bytes() != raw
        import_from_pc(pc, office, file, repeat_file, entries)
        phone.get_by_role("link", name="목록", exact=True).click()
        phone.get_by_role("button", name="현장 기록 이어보기", exact=True).click()
        expect(phone.get_by_label("신청인", exact=True)).to_have_value(draft_name)
        print("배차·등록 없는 오프라인 현장 접수 2건, PIN 초안 복원, 암호 파일, PC 미리보기·미배정 접수·중복 방지 통과")


def main():
    with pc_server() as office, mobile_server() as site, sync_playwright() as pw, TemporaryDirectory() as tmp:
        with pw.chromium.launch(executable_path=os.getenv("CHROME") or pw.chromium.executable_path) as browser:
            with browser.new_context() as pc:
                api(pc, office, "setup", {"username": "local_intake_test", "display_name": "가상 접수 담당자",
                                          "password": "local-intake-test-fixture"})
                check_local_intake_roundtrip(browser, pc, office, site, Path(tmp))


if __name__ == "__main__":
    main()
