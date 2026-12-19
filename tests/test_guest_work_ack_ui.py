"""PC 보류 건만 재검토한 뒤 같은 파일에서 확인 QR을 받는다."""
import json
import os
import re
import base64
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from playwright.sync_api import expect, sync_playwright

import test_guest_work_ack as fixtures
from dgpc import guest_work
from support.servers import mobile_server
from test_workflow_mobile import open_mobile, route, seed


def main():
    case = fixtures.WorkAckTests("test_signed_ack")
    case.setUp()
    try:
        case.batch = case.assign(case.request()[0], case.request()[0])
        with patch.object(guest_work, "_ticket_header", return_value=b""):
            pack = case.pack()
        entries = [case.entry("collection", seq=1, qty=[1], confirmed=[3], reason="부분 수거", additions=[]),
                   case.entry("unload", site="가상 반입지", weight_kg=12)]
        envelope = case.work(pack, entries)["file"]
        url = f"http://127.0.0.1:{case.port}/"
        with mobile_server() as site, sync_playwright() as p, TemporaryDirectory() as tmp:
            browser = p.chromium.launch(executable_path=os.getenv("CHROME") or p.chromium.executable_path)
            page = browser.new_page()
            page.context.add_cookies([{"name":"dg_s", "value":case.worker_token, "url":url}])
            page.goto(url + "#/results")
            review = page.get_by_role("region", name="현장 업무 결과 확인")
            review.get_by_label("현장 업무 결과 파일").set_input_files({
                "name":"현장결과.dgwork", "mimeType":"application/octet-stream", "buffer":json.dumps(envelope).encode()})
            save = review.get_by_role("button", name="확인한 결과 반영")
            qr = review.get_by_role("img", name="PC 반영 확인 QR")
            expect(review).to_contain_text("반영 예정 1건 · 보류 1건")
            save.click()
            expect(review).to_contain_text("반영 1건 · 이미 반영 0건 · 보류 1건")
            expect(qr).to_have_count(0)
            review.get_by_role("button", name="다시 미리보기").click()
            review.get_by_role("button", name="이 건의 실물 배출표 확인").click()
            expect(review).to_contain_text("1장 부족")
            expect(save).to_have_count(0)
            case.receive_collection_stock()
            review.get_by_role("button", name="다시 미리보기").click()
            expect(review).to_contain_text("반영 예정 1건")
            save.click()
            expect(review).to_contain_text("반영 1건 · 이미 반영 1건")
            expect(qr).to_be_visible()
            review.get_by_text("카메라 없이 확인 코드 사용").click()
            code = review.get_by_label("PC 반영 확인 코드").input_value()
            _, phone = open_mobile(browser, site)
            seed(phone, {}, registered=False)
            pending = case.entry("intake", name="가상 보류 신청", phone="01000000001", address="가상 남은 주소",
                                 dong="충장동", items=[{"name":"합성 탁자", "qty":1}])
            draft = {"id":case.entry("unload")["id"], "kind":"unload", "values":{"site":"합성 초안 반입지", "weight_kg":"11"}}
            phone.evaluate("""async ({pack,entries,draft}) => {
                const S = await import('./store.js');
                await S.putSecure('guestList', pack);
                await S.putSecure('guestWorkJournal', [{...pack, entries, draft, exported:entries.length, revision:1}]);
                navigator.mediaDevices.getUserMedia = async () => { throw new Error('가상 카메라 없음'); };
            }""", {"pack":pack, "entries":[*entries,pending], "draft":draft})
            route(phone, "#/guest-list")
            cleanup = phone.get_by_role("button", name="반영한 기록 정리")
            expect(cleanup).to_have_count(0)
            phone.get_by_role("button", name="PC 반영 확인 QR 읽기").click()
            expect(phone.get_by_text("카메라를 열 수 없습니다.", exact=False)).to_be_visible()
            phone.get_by_text("카메라 없이 확인 코드 입력").click()
            phone.get_by_label("PC 반영 확인 코드").fill(code)
            phone.get_by_role("button", name="확인 코드 적용").click()
            dialog = phone.get_by_role("dialog")
            fingerprint = re.search(r"[0-9A-F]{4}(?:-[0-9A-F]{4}){2}", review.inner_text()).group()
            expect(dialog).to_contain_text(fingerprint)
            dialog.get_by_role("button", name="지문 일치").click()
            expect(cleanup).to_be_visible()
            cleanup.click()
            expect(dialog).to_contain_text("2건")
            expect(dialog).to_contain_text("나머지 1건")
            expect(dialog).to_contain_text("초안")
            phone.get_by_role("button", name="반영 확인 후 정리").click()
            expect(phone.get_by_text("PC 반영 확인 · 방문 기록 정리 완료")).to_be_visible()
            expect(phone.get_by_role("button", name=re.compile(r"다음 수거지 · 2번"))).to_be_visible()
            expect(phone.get_by_role("button", name="1번 수거 결과 기록")).to_have_count(0)
            phone.get_by_role("button", name="입력 중인 하차 기록 이어쓰기").click()
            expect(phone.get_by_label("하차지")).to_have_value("합성 초안 반입지")
            phone.get_by_role("button", name="하차 기록 저장").click()
            phone.get_by_role("button", name="2번 수거 결과 기록").click()
            phone.get_by_label("변동·미수거 사유").fill("가상 수거지에 없음")
            phone.get_by_role("button", name="수거 결과 저장").click()
            with phone.expect_download() as event:
                phone.get_by_role("button", name="결과 파일 저장").click()
            filename = event.value.suggested_filename
            assert "2건정리후" in filename
            path = Path(tmp) / filename
            event.value.save_as(path)
            remaining_file = json.loads(path.read_text("utf8"))
            decode = lambda data: base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
            remaining = json.loads(AESGCM(decode(pack["return_key"])).decrypt(decode(remaining_file["iv"]),
                                   decode(remaining_file["ciphertext"]), pack["ticket"].encode()))["entries"]
            assert remaining[0] == pending
            assert remaining[1] == {"id":draft["id"], "kind":"unload", "site":"합성 초안 반입지", "weight_kg":11}
            assert len(remaining) == 3 and remaining[2]["seq"] == 2 and remaining[2]["reason"] == "가상 수거지에 없음"
            review.get_by_label("현장 업무 결과 파일").set_input_files(path)
            save.click()
            expect(review).to_contain_text("반영 3건 · 이미 반영 0건")
            review.get_by_text("카메라 없이 확인 코드 사용").click()
            new_code = review.get_by_label("PC 반영 확인 코드").input_value()
            tomorrow = phone.evaluate("async ()=>(await import('./core.js')).todayKST(1)")
            phone.clock.set_fixed_time(datetime.fromisoformat(tomorrow+"T08:00:00+09:00"))
            route(phone, "#/guest-list")
            expect(phone.get_by_text("받은 배차 목록이 없습니다.", exact=False)).to_be_visible()
            phone.get_by_role("button", name="PC 반영 확인 QR 읽기").click()
            phone.get_by_text("카메라 없이 확인 코드 입력").click()
            phone.get_by_label("PC 반영 확인 코드").fill(new_code)
            phone.get_by_role("button", name="확인 코드 적용").click()
            expect(cleanup).to_be_visible()
            cleanup.click()
            phone.get_by_role("button", name="반영 확인 후 정리").click()
            expect(phone.get_by_role("button", name="결과 파일 저장")).to_have_count(0)
            browser.close()
    finally:
        case.tearDown()
    print("PC 보류·실물 확인·부족분 입고·재검토·중복 제외 반영·구 배차 코드 입력 및 지문 대조·기록 정리 통과")


if __name__ == "__main__":
    main()
