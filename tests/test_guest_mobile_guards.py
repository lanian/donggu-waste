"""조회용 QR 저장 재시도·교체 취소·구본 거절, 일반 수거 기록 보존.

카메라의 판독 문자열만 가상으로 전달한다. 목록 암호·QR 조각·PIN·IndexedDB는 실제 경로를 쓴다.
"""
import base64
import json
import os
import re
import sys
import uuid
import zlib
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pc"))
import dgproto
from support.servers import mobile_server
from test_workflow_mobile import daylist, event, open_mobile, route, seed, stop


def guest_qr(payload):
    key = AESGCM.generate_key(bit_length=256)
    bundle = uuid.uuid4()
    context = "DGVIEW1:" + bundle.hex
    nonce = os.urandom(12)
    data = zlib.compress(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    envelope = nonce + AESGCM(key).encrypt(nonce, data, context.encode("ascii"))
    return [context + ":" + base64.urlsafe_b64encode(key).decode("ascii").rstrip("="),
            *["DGV1." + f for f in dgproto.split_frames(envelope, bundle.bytes)]]


def scan(page, payload):
    page.evaluate("frames => { window.guestFrames = frames; }", guest_qr(payload))
    page.get_by_role("button", name="배차 QR 읽기", exact=True).click()


def nearby_lists(page, today):
    stops = [stop(i, today, lat=35.15 + i / 10000, lon=126.92) for i in range(1, 20)]
    stops[2]['status'] = 'DONE'
    stops[3]['removed'] = True
    stops[4]['status'] = 'CANCELLED'
    stops[5]['pii_purged'] = True
    stops[6]['lat'] += .1
    stops[7]['lon'] = None
    events = [event(18, 'LOCATION_FIX', lat=stops[0]['lat'], lon=126.92),
              event(10, 'ATTEMPT', outcome='NOT_COLLECTED'),
              event(10, 'ITEM_RESULT', line_id='line-10', qty_confirmed=2, qty_collected=1)]
    seed(page, {'daylist': daylist(today, stops), 'events': events,
                'fieldStops': [stop(99, today, lat=35.1501, lon=126.92)]})
    route(page, '#/stop/workflow-1')
    nearby = page.locator('details').filter(has=page.get_by_text('주변 신청', exact=True))
    memo = page.get_by_role('textbox', name='현장 메모', exact=True)
    memo.fill('거리 확인 중 작성한 메모')
    page.context.set_offline(True)
    nearby.locator('summary').click()
    rows = nearby.get_by_role('listitem')
    expect(rows).to_have_count(10)
    expect(rows.nth(0)).to_contain_text('18번')
    expect(rows.nth(0)).to_contain_text('0m')
    expect(rows.nth(1)).to_contain_text('2번')
    expect(rows.nth(2)).to_contain_text('9번')
    expect(rows.nth(3)).to_contain_text('10번')
    expect(nearby).not_to_contain_text('99번')
    expect(nearby).to_contain_text('좌표 없는')
    expect(memo).to_have_value('거리 확인 중 작성한 메모')
    route(page, '#/stop/workflow-8')
    nearby.locator('summary').click()
    expect(nearby).to_contain_text('같은 배출 주소')
    expect(nearby.get_by_role('listitem')).to_have_count(0)
    guest = {'schema': 'dg.guest-work/1', 'work_date': today, 'crew': '가상팀', 'crew_id': 'crew',
             'assign_ver': 1, 'issue_no': 1, 'ticket': 'ticket', 'return_key': 'A' * 43,
             'stops': [{'seq': i, 'address': a, 'dong': '가상동', 'items': []}
                       for i, a in enumerate(['시험로 1', '시험로  1', '시험로 2', '시험로 1'], 1)]}
    seed(page, {}, registered=False)
    page.evaluate("""async list => {const S=await import('./store.js');await S.putSecure('guestList',list);
      await S.putSecure('guestWorkJournal',[{ticket:list.ticket,crew:list.crew,work_date:list.work_date,
        exported:0,revision:1,entries:[{id:'result4',kind:'collection',seq:4,qty:[1],confirmed:[1],additions:[]}]}]);}""", guest)
    route(page, '#/guest-list')
    first = page.get_by_role('list', name='방문 순서').locator(':scope > li').first
    address = first.get_by_role('heading').get_by_role('button')
    address.click()
    first.locator('summary').click()
    matches = first.locator('details')
    expect(matches).to_contain_text('같은 배출 주소')
    expect(matches.get_by_role('listitem')).to_have_count(1)
    matches.get_by_role('button', name=re.compile('2번')).click()
    expect(page.get_by_role('heading', name='2번 · 시험로 1')).to_be_focused()
    guest['schema'] = 'dg.guest-list/1'
    del guest['ticket'], guest['return_key']
    page.evaluate("async list => (await import('./store.js')).putSecure('guestList',list)", guest)
    route(page, '#/guest-list')
    expect(first.get_by_text('미기록', exact=True)).to_have_count(0)
    expect(first.get_by_role('button', name='1번 수거 결과 기록')).to_have_count(0)
    address.click()
    first.locator('summary').click()
    expect(matches).to_contain_text('처리 여부')
    expect(matches.get_by_role('listitem')).to_have_count(2)
    version2 = {**guest, 'schema': 'dg.guest-list/2', 'issue_no': 2,
                'nearby': {'1': [[2, 18], [3, 67]], '2': [[1, 18]], '3': [[1, 67]]}}
    page.evaluate("async list => (await import('./store.js')).putSecure('guestList',(await import('./guest-list.js')).validateGuestList(list))", version2)
    route(page, '#/guest-list')
    address.click()
    first.locator('summary').click()
    expect(matches).to_contain_text('직선 500m')
    expect(matches).to_contain_text('QR 발급 때 가까운 10곳 중')
    expect(matches.get_by_role('listitem').nth(0)).to_contain_text('18m')
    expect(matches.get_by_role('listitem').nth(1)).to_contain_text('67m')
    expect(matches).to_contain_text('처리 여부')
    work2 = {**version2, 'schema': 'dg.guest-work/2', 'return_key': 'A' * 43, 'ticket': 'ticket',
             'nearby': {'1': [[4, 2], [3, 67]], '3': [[1, 67]], '4': [[1, 2]]}}
    page.evaluate("async list => (await import('./store.js')).putSecure('guestList',(await import('./guest-list.js')).validateGuestList(list))", work2)
    route(page, '#/guest-list')
    address.click()
    first.locator('summary').click()
    expect(matches.get_by_role('listitem')).to_have_count(1)
    expect(matches.get_by_role('listitem')).to_contain_text('3번')
    expect(matches).not_to_contain_text('처리 여부')
    page.context.set_offline(False)


def main():
    with mobile_server() as url, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("CHROME") or pw.chromium.executable_path)
        ctx, page = open_mobile(browser, url)
        try:
            today = page.evaluate("async () => (await import('./core.js')).todayKST()")
            state = {"daylist": daylist(today, [stop(1, today)]), "events": [event(1)]}
            seed(page, state, registered=False)
            page.evaluate("""() => {
                window.jsQR = () => guestFrames.length ? { data: guestFrames.shift() } : null;
                navigator.mediaDevices.getUserMedia = async () => {
                    const canvas = document.createElement('canvas'); canvas.width = canvas.height = 40;
                    const stream = canvas.captureStream(10);
                    const track = stream.getVideoTracks()[0];
                    const draw = () => {
                        if (track.readyState !== 'ended') {
                            canvas.getContext('2d').fillRect(0, 0, 1, 1); setTimeout(draw, 100);
                        }
                    };
                    draw(); return stream;
                };
            }""")
            normal = """async () => { const C = await import('./core.js'), S = await import('./store.js');
                const disk = await S.getSecure('state');
                return [C.st.events, C.st.daylist, disk.events, disk.daylist]; }"""
            original = page.evaluate(normal)
            current = {"schema": "dg.guest-list/1", "work_date": today, "crew": "가상 1팀", "crew_id": "mock-1",
                       "assign_ver": 2, "issue_no": 11, "stops": [
                           {"seq": 1, "dong": "가상동", "address": "시험로 원주소", "items": [
                               {"name": "시험 의자", "spec": "", "qty": 2, "unit": "개"}]}]}
            guest = "async () => (await import('./store.js')).getSecure('guestList')"
            page.evaluate("async list => (await import('./store.js')).putSecure('guestList', list)", current)
            route(page, "#/guest-list")
            newer = {**current, "issue_no": 12, "stops": [{**current["stops"][0], "address": "시험로 변경주소"}]}
            page.evaluate("""() => {
                window.guestPut = IDBObjectStore.prototype.put;
                IDBObjectStore.prototype.put = function (record, key) {
                    if (key === 's:guestList') throw new DOMException('시험 저장 실패', 'QuotaExceededError');
                    return window.guestPut.apply(this, arguments);
                };
            }""")
            scan(page, newer)
            retry = page.get_by_role("button", name="조회 목록 저장 다시 시도", exact=True)
            expect(retry).to_be_visible(timeout=10000)
            assert page.evaluate(guest) == current
            assert page.evaluate(normal) == original
            page.evaluate("() => { IDBObjectStore.prototype.put = window.guestPut; }")
            retry.click()
            expect(page.get_by_role("heading", name="1번 · 시험로 변경주소")).to_be_visible()
            assert page.evaluate(guest) == newer
            assert page.evaluate(normal) == original

            scan(page, {**newer, "crew": "가상 2팀", "crew_id": "mock-2", "issue_no": 13, "stops": []})
            dialog = page.get_by_role("dialog", name="조회 목록을 바꿀까요?")
            expect(dialog).to_be_visible()
            dialog.get_by_role("button", name="취소", exact=True).click()
            expect(page.get_by_role("heading", name="1번 · 시험로 변경주소")).to_be_visible()
            assert page.evaluate(guest) == newer

            scan(page, current)
            expect(page.get_by_text("이전 배차 QR입니다.", exact=False)).to_be_visible()
            assert page.evaluate(guest) == newer
            assert page.evaluate(normal) == original

            final = {**newer, "issue_no": 15, "stops": []}
            codes = guest_qr(final)
            page.evaluate("frames => { window.guestFrames = frames; }", [guest_qr(newer)[0], codes[0]])
            restart = page.get_by_role("button", name="열쇠부터 다시 읽기", exact=True)
            restart.click()
            expect(page.get_by_text("다른 열쇠 QR입니다.", exact=False)).to_be_visible()
            expect(page.get_by_text("열쇠 읽음", exact=True)).to_be_visible()
            assert page.evaluate(guest) == newer
            restart.click()
            expect(page.get_by_text("1단계 · 열쇠 QR", exact=True)).to_be_visible()
            expect(page.get_by_text("열쇠 읽음", exact=True)).to_have_count(0)
            page.evaluate("frames => { window.guestFrames = frames; }", codes)
            expect(page.get_by_text("이번 배차에는 방문할 수거지가 없습니다.")).to_be_visible()
            assert page.evaluate(guest) == final
            assert page.evaluate(normal) == original
            nearby_lists(page, today)
            print("저장 재시도, 교체 취소, 구본 거절, 새 열쇠로 다시 읽기, 빈 배차, 일반 업무 상태 보존 및 주변 신청 조회 통과")
        finally:
            ctx.close()
            browser.close()


if __name__ == "__main__":
    main()
