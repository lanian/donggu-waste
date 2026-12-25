"""결과 보내기: D-코드 저장 실패 때 성공·개인정보 삭제 안내 금지와 재시도, 첫 공유 취소 뒤 수정 가능 상태 유지.

실행: python tests/test_mobile_result_release.py [시험 이름 ...] (CHROME=Chromium 실행 파일, 이름 없으면 전부)
실제 PIN·암호화 IndexedDB를 쓰고, 자료는 모두 가상 자료다.
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

from support.servers import mobile_server, unlock
from support.mobile import action, daylist, dgproto, event, open_mobile, seed, stop
from support.browser import launch_browser
from support.checks import ok, passed

CODE = "ABCDEFGH"
SHOTS = Path(os.environ.get("DG_TEST_DIR") or tempfile.mkdtemp(prefix="dg-result-release-")) / "shots"


def route(page, hash_):
    page.evaluate("async h => { location.hash = h; await (await import('./core.js')).render(); }", hash_)


def disk_state(page):
    return page.evaluate("async () => (await import('./store.js')).getSecure('state')")


def memory_state(page):
    return page.evaluate("async () => JSON.parse(JSON.stringify((await import('./core.js')).st))")


def break_storage(page):
    page.evaluate("""() => { window.__releasePut = IDBObjectStore.prototype.put;
        IDBObjectStore.prototype.put = function (value, key) {
            if (key === 's:state') throw new DOMException('synthetic release quota', 'QuotaExceededError');
            return window.__releasePut.apply(this, arguments); }; }""")


def restore_storage(page):
    page.evaluate("() => { IDBObjectStore.prototype.put = window.__releasePut; }")


def export_entry(first=1, last=1, code=CODE):
    return {"from": first, "to": last, "code": code, "name": f"DG_R_가상_{first}-{last}.dgr", "at": "2026-11-20T00:00:00.000Z", "confirmed": False}


def enter_code(page, code=CODE):
    page.get_by_label("결과 반영 코드 (D-)").fill(code)
    page.get_by_role("button", name="결과 반영 코드 입력", exact=True).click()


# ------------------------------------------------------------ 1. D-코드 저장 실패
def release_save_failure(browser, url):
    print("\n— D-코드: 저장 실패 때 완료로 알리지 않고 같은 코드로 재시도 —")
    ctx, page = open_mobile(browser, url)
    try:
        today = page.evaluate("async () => (await import('./core.js')).todayKST()")
        seed(page, {"daylist": daylist(today, [stop(1, today)]), "events": [event(1, outcome="DONE")], "exports": [export_entry()]})
        route(page, "#/export")
        break_storage(page)
        enter_code(page)
        page.wait_for_function("async () => (await import('./core.js')).saveFailed === true")
        expect(page.get_by_text("PC 반영이 확인되었습니다", exact=False)).to_have_count(0)
        expect(page.get_by_text("개인정보를 이 휴대폰에서 지웠습니다", exact=False)).to_have_count(0)
        ok(True, "저장 실패 때 'PC 반영 확인'·'개인정보를 지웠습니다'를 띄우지 않음")
        alert = page.locator(".code-card [role=alert]")
        expect(alert).to_contain_text("저장하지 못했습니다")
        expect(alert).to_contain_text("같은 코드")
        ok(True, "저장 실패와 같은 코드로 재시도하라는 안내가 코드 칸에 남음")
        mem = memory_state(page)
        ok(mem["exports"][0]["confirmed"] is False and mem["releasedSeq"] == 0 and mem["daylist"]["stops"][0]["name"] == "가상 주민 1"
           and not mem["daylist"]["stops"][0].get("pii_purged"), "화면의 상태도 저장된 내용 그대로(미확인·개인정보 유지)")
        expect(page.get_by_label("결과 반영 코드 (D-)")).to_have_value(CODE)

        # 앱을 다시 열어 기존 PIN으로 확인: 미확인이고 가상 주민 이름이 남아 있다 → 화면 안내와 같은 상태
        page.reload()
        unlock(page)
        stored = disk_state(page)
        ok(stored["exports"][0]["confirmed"] is False and stored["releasedSeq"] == 0 and stored["daylist"]["stops"][0]["name"] == "가상 주민 1",
           "다시 열어도 결과는 미확인·개인정보는 그대로(안내와 실제 저장 상태가 같음)")

        # 같은 D-코드로 재시도 → 저장 성공 뒤에만 완료 안내
        route(page, "#/export")
        break_storage(page)
        enter_code(page)
        page.wait_for_function("async () => (await import('./core.js')).saveFailed === true")
        expect(page.locator(".code-card [role=alert]")).to_contain_text("저장하지 못했습니다")
        restore_storage(page)
        page.get_by_role("button", name="결과 반영 코드 입력", exact=True).click()
        expect(page.get_by_text("PC 반영이 확인되었습니다 · 끝난 1곳의 개인정보를 이 휴대폰에서 지웠습니다", exact=False)).to_be_visible()
        ok(True, "저장소가 돌아온 뒤 같은 D-코드로 다시 눌러 확인 완료")
        stored = disk_state(page)
        ok(stored["exports"][0]["confirmed"] is True and stored["releasedSeq"] == 1 and stored["daylist"]["stops"][0].get("pii_purged")
           and stored["daylist"]["stops"][0].get("name") != "가상 주민 1", "성공 뒤 저장된 상태: 확인됨·개인정보 정리됨")
        ok(not page.evaluate("async () => (await import('./core.js')).saveFailed"), "저장 실패 표시가 풀림")
        page.reload()
        unlock(page)
        stored = disk_state(page)
        ok(stored["exports"][0]["confirmed"] is True and stored["releasedSeq"] == 1 and stored["daylist"]["stops"][0].get("pii_purged")
           and "가상 주민 1" not in str(stored["daylist"]["stops"][0]), "앱을 다시 열어도 확인 상태와 개인정보 정리가 유지됨")
    finally:
        ctx.close()


def release_double_tap(browser, url):
    print("\n— D-코드: 저장 중 두 번 눌러도 한 번만 처리 —")
    ctx, page = open_mobile(browser, url)
    try:
        today = page.evaluate("async () => (await import('./core.js')).todayKST()")
        seed(page, {"daylist": daylist(today, [stop(1, today)]), "events": [event(1, outcome="DONE")], "exports": [export_entry()]})
        route(page, "#/export")
        page.get_by_label("결과 반영 코드 (D-)").fill(CODE)
        button = page.get_by_role("button", name="결과 반영 코드 입력", exact=True)
        button.evaluate("b => { b.click(); b.click(); }")
        expect(page.get_by_text("PC 반영이 확인되었습니다", exact=False)).to_be_visible()
        stored = disk_state(page)
        ok(stored["exports"][0]["confirmed"] is True and stored["releasedSeq"] == 1, "정상 저장에서는 바로 확인 완료")
    finally:
        ctx.close()


def right_code_clears_the_wrong_code_alert(browser, url):
    print("\n— 틀린 코드 뒤 맞는 코드: 앞의 오류 알림이 남지 않음 —")
    ctx, page = open_mobile(browser, url)
    try:
        today = page.evaluate("async () => (await import('./core.js')).todayKST()")
        photo = {"request_id": "workflow-1", "kind": "PHOTO_META",
                 "body": {"photo_id": "photo-1", "phase": "BEFORE", "sha256": "0" * 64, "bytes": 3, "line_id": None}}
        seed(page, {"daylist": daylist(today, [stop(1, today)]), "events": [photo, event(1, outcome="DONE")], "exports": [export_entry(1, 2)],
                    "photoExports": [{"code": "HGFEDCBA", "ids": ["photo-1"], "name": "DG_P_가상.dgp", "at": "2026-11-20T00:00:00.000Z"}]})
        route(page, "#/export")
        alert = page.locator(".toast.bad")
        enter_code(page, "ZZZZZZZZ")
        expect(alert).to_have_count(1)
        enter_code(page)
        expect(page.get_by_text("PC 반영이 확인되었습니다", exact=False)).to_be_visible()
        expect(alert).to_have_count(0)
        ok(True, "결과 반영 코드가 맞으면 앞의 빨간 알림이 사라짐")

        def photo_code(code):
            page.locator(".photo-code-card").evaluate("card => { card.open = true; }")
            page.get_by_label("사진 회수 코드 (P-)").fill(code)
            page.get_by_role("button", name="사진 회수 코드 입력", exact=True).click()
        photo_code("ZZZZZZZZ")
        expect(alert).to_have_count(1)
        photo_code("HGFEDCBA")
        expect(page.get_by_text("사진 1장 회수가 확인되었습니다", exact=False)).to_be_visible()
        expect(alert).to_have_count(0)
        ok(True, "사진 회수 코드도 같다([오늘 자료 정리]를 가리지 않음)")

        # 코드와 상관없는 오류는 직접 닫을 때까지 남아야 한다
        photo_code("ZZZZZZZZ")
        page.evaluate("async () => (await import('./core.js')).toast('가상 저장 오류', 'bad')")
        photo_code("HGFEDCBA")
        expect(page.get_by_text("사진 1장 회수가 확인되었습니다", exact=False).last).to_be_visible()
        expect(alert).to_have_text("가상 저장 오류닫기 ✕")
        ok(True, "코드와 상관없는 오류 알림은 지우지 않음")
    finally:
        ctx.close()


# ------------------------------------------------------------ 2. 첫 공유 취소
SHARE_STUB = """mode => {
    window.__shares = [];
    navigator.canShare = () => true;
    navigator.share = async data => {
        window.__shares.push(data.files[0].name);
        if (window.__shareMode === 'cancel') throw new DOMException('synthetic share cancel', 'AbortError');
    };
    window.__shareMode = mode;
}"""


def field_stop(date):
    return {"request_id": "field-1", "receipt_no": "현장-1", "seq": 1, "req_ver": 0, "assign_ver": 1, "status": "ASSIGNED", "planned_date": date,
            "name": "가상 현장 주민", "phone": "01000000001", "address": "가상시 가상동 현장길 1", "dong": "가상동", "field": True,
            "items": [{"line_id": "field-line-1", "name": "가상 의자", "spec": "시험용", "unit": "EA", "unit_label": "개", "qty": 1,
                       "price_status": "CONFIRMED", "unit_price": 1000, "amount": 1000}]}


def editable(page):
    return page.evaluate("async () => !!(await import('./core.js')).fieldEditable('field-1')")


def share_cancel_keeps_editable(browser, url):
    print("\n— 첫 결과 파일 공유 취소: 보낼 기록과 접수 수정 가능 상태 유지 —")
    ctx, page = open_mobile(browser, url)
    try:
        today = page.evaluate("async () => (await import('./core.js')).todayKST()")
        seed(page, {"daylist": daylist(today, []), "fieldStops": [field_stop(today)],
                    "events": [{"request_id": "field-1", "kind": "FIELD_INTAKE", "body": {"name": "가상 현장 주민"}}]})
        ok(editable(page), "내보내기 전 현장 접수는 수정 가능")
        route(page, "#/export")
        expect(page.get_by_text("보낼 기록 1건", exact=False).first).to_be_visible()
        page.evaluate(SHARE_STUB, "cancel")
        page.get_by_role("button", name="결과 파일 만들어 보내기 (1건)", exact=True).click()
        expect(page.get_by_text("보내기를 취소했습니다", exact=False)).to_be_visible()
        ok(page.evaluate("() => window.__shares.length") == 1, "공유창이 한 번 열렸고 취소됨")
        expect(page.get_by_text("보낼 기록 1건", exact=False).first).to_be_visible()
        expect(page.get_by_text("확인 대기 1건", exact=False)).to_have_count(0)
        ok(True, "취소 뒤에도 '보낼 기록 1건'(확인 대기로 바뀌지 않음)")
        ok(editable(page), "취소 뒤에도 현장 접수 수정 가능")
        stored = disk_state(page)
        ok(stored["exports"] == [] and stored["releasedSeq"] == 0, "취소한 파일의 확인 정보는 저장에 남지 않음")
        expect(page.get_by_role("button", name="결과 파일 만들어 보내기 (1건)", exact=True)).to_be_enabled()

        # 이번에는 실제로 보낸다 → 그 파일의 코드는 유효하게 남고, 다음 공유를 취소해도 지워지지 않는다
        page.evaluate("() => { window.__shareMode = 'send'; }")
        page.get_by_role("button", name="결과 파일 만들어 보내기 (1건)", exact=True).click()
        expect(page.get_by_text("확인 대기 1건", exact=False).first).to_be_visible()
        sent = disk_state(page)["exports"]
        ok(len(sent) == 1 and not sent[0]["confirmed"], "실제로 보낸 파일은 확인 대기로 남음")
        ok(not editable(page), "내보낸 뒤에는 현장 접수를 직접 고치지 않음(PC가 받았을 수 있음)")
        page.evaluate("""async () => { const C = await import('./core.js');
            await C.addEvent(C.st.fieldStops[0], 'FIELD_MEMO', { text: '가상 메모' }); await C.render(); }""")
        page.evaluate("() => { window.__shareMode = 'cancel'; }")
        page.get_by_role("button", name="결과 파일 만들어 보내기 (2건)", exact=True).click()
        expect(page.get_by_text("보내기를 취소했습니다", exact=False)).to_be_visible()
        stored = disk_state(page)
        ok([x["code"] for x in stored["exports"]] == [sent[0]["code"]], "앞서 실제로 내보낸 파일의 확인 정보는 그대로")
        expect(page.get_by_text("보낼 기록 1건 · 확인 대기 1건", exact=False).first).to_be_visible()
        ok(not editable(page), "이미 내보낸 접수는 뒤의 공유 취소로 다시 수정 가능해지지 않음")
        enter_code(page, sent[0]["code"])
        expect(page.get_by_text("PC 반영이 확인되었습니다", exact=False)).to_be_visible()
        stored = disk_state(page)
        ok(stored["exports"][0]["confirmed"] is True and stored["releasedSeq"] == 1, "앞서 내보낸 파일의 D-코드는 계속 유효")
    finally:
        ctx.close()


# ------------------------------------------------------------ 4. 결과 반영 뒤 다시 배차한 곳 · 정리한 휴대폰
def rid(number):
    return f"00000000-0000-4000-8000-00000000000{number}"


def visit(number, date, **extra):
    """목록 묶음으로 받을 수 있는 가상 방문(접수·품목 ID가 UUID, 의자 2개)."""
    item = {**stop(number, date)["items"][0], "line_id": f"00000000-0000-4000-8000-0000000000a{number}", "qty": 2, "amount": 2000}
    return stop(number, date, request_id=rid(number), lat=35.1 + number / 100, lon=126.9, **{"items": [item], **extra})


def result(number, collected, outcome, *more):
    line = {"line_id": f"00000000-0000-4000-8000-0000000000a{number}", "qty_confirmed": 2, "qty_collected": collected, "reason": ""}
    return [{**e, "request_id": rid(number)} for e in (*more, event(number, "ITEM_RESULT", **line), event(number, outcome=outcome))]


def pc_keys(page):
    """시험 안의 가상 PC: 이 키로 서명한 목록만 이 휴대폰이 받는다."""
    page.evaluate("""async () => {
        const P = await import('./proto.js'), S = await import('./store.js'), pc = await P.generateDeviceKeys();
        await S.putRaw('test-pc-sign', pc.sign.privateKey);
        window.__workflowPc = { pcKexPub: await P.exportRaw(pc.kex.publicKey), pcSignPub: await P.exportRaw(pc.sign.publicKey) };
    }""")


def scan_list(page, day, stops, ver, *, released=True, again=False):
    """PC가 만든 목록 QR의 조각을 모두 읽은 상태에서 저장까지. released: PC가 지금까지의 기록을 모두 받았다고 알린다. again: 방금 읽은 같은 QR."""
    fee = page.evaluate("async () => (await import('./fees-data.js')).BUILTIN_FEES.version_id")
    compact = dgproto.compact_daylist({"work_date": day, "crew": "가상 수거팀", "assign_ver": ver, "fee_table": {"version_id": fee}, "stops": stops}, {})
    page.evaluate("""async ({ compact, released, again }) => {
        const P = await import('./proto.js'), S = await import('./store.js'), { st } = await import('./core.js');
        if (released) compact.rel = { seq: 0, ph: [], g: st.gens.map(({ gen }) => [gen, Math.max(0, ...st.events.filter(e => e.gen === gen).map(e => e.seq))]) };
        const dev = await S.getRaw('device'), bundleId = P.randomBytes(16);
        if (!again) window.__frames = P.splitFrames((await P.seal(compact, { btype: P.TYPE_DAYLIST, bundleId, deviceId: dev.id, assignVer: compact.assign_ver, dataVer: 1,
            signerKeyId: P.randomBytes(8) }, dev.kex.publicKey, await S.getRaw('test-pc-sign'))).bytes, bundleId, 700);
        const col = new P.Collector();
        let key;
        for (const frame of window.__frames) key = col.add(frame).key;
        await S.saveCollectedBundle(key, col.bundles[key], 0);
    }""", {"compact": compact, "released": released, "again": again})
    route(page, "#/scan")
    page.get_by_role("button", name="받은 QR 저장 다시 시도", exact=True).click()
    expect(page.get_by_text("목록을 받았습니다", exact=True)).to_be_visible()


def home(page):
    page.evaluate("async () => { const C = await import('./core.js'); C.st.lastReceipt = null; C.ui.receipt = null; await C.commit(); }")
    route(page, "#/home")


def first_result(page):
    """1번 일부 수거·2번 미수거까지 PC 반영이 확인돼 이름·주소를 지운 휴대폰."""
    pc_keys(page)
    today = page.evaluate("async () => (await import('./core.js')).todayKST()")
    memo = event(1, "FIELD_MEMO", text="가상 지운 메모")
    seed(page, {"daylist": daylist(today, [visit(1, today), visit(2, today), visit(3, today)]), "navApp": "geo",
                "events": result(1, 1, "PARTIAL", memo) + result(2, 0, "NOT_COLLECTED"), "exports": [export_entry(1, 5)]})
    route(page, "#/export")
    enter_code(page)
    expect(page.get_by_text("끝난 2곳의 개인정보를 이 휴대폰에서 지웠습니다", exact=False)).to_be_visible()
    mark = memory_state(page)["events"][2]["event_id"][:8]
    left = {**visit(1, today)["items"][0], "prior_collected": 1}
    again = visit(1, today, revisit=True, redispatched=mark, items=[left])
    return today, again, visit(2, today, revisit=True), visit(3, today)


def names(page):
    return {s["request_id"][-1]: s["name"] for s in disk_state(page)["daylist"]["stops"]}


def redispatched_visit_shows_address_again(browser, url):
    print("\n— 결과 반영 뒤 다시 배차한 곳만 이름·전화·주소를 다시 보임 —")
    ctx, page = open_mobile(browser, url)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    try:
        today, again, ended, waiting = first_result(page)
        shown, hidden = "가상 주민 1", ""
        scan_list(page, today, [again, ended, waiting], 2)
        ok(names(page) == {"1": shown, "2": hidden, "3": "가상 주민 3"}, "다시 배차한 1번만 이름·주소가 돌아오고, 그냥 다시 실린 2번은 지운 채로")
        home(page)
        action(page, "1번 수거 이어가기")
        card = page.locator(f".stop[href='#/stop/{rid(1)}']")
        expect(card).to_contain_text(shown)
        expect(card).to_contain_text("가상시 가상동 시험길 1")
        expect(card.locator(".stop-state")).to_have_text("방문 전")
        expect(card).to_contain_text("남음 1개")
        expect(page.get_by_role("button", name="1번 전화", exact=True)).to_be_enabled()
        page.evaluate("() => { window.__opened = []; window.__dgExternal = url => window.__opened.push(url); }")
        page.get_by_role("button", name="1번 길안내").first.click()
        page.wait_for_function("() => window.__opened.length === 1")
        ok("35.11" in page.evaluate("() => window.__opened[0]"), "첫 화면의 지금 할 일·카드·전화·길안내가 1번을 가리킴")
        page.screenshot(path=str(SHOTS / "redispatched-home.png"), full_page=True)
        route(page, f"#/stop/{rid(1)}")
        expect(page.locator(".who .name")).to_have_text(shown)
        expect(page.locator(".who .phone a")).to_be_visible()
        expect(page.get_by_text("재방문 건입니다.", exact=False)).to_be_visible()
        ok("가상 지운 메모" not in str(disk_state(page)), "앞 방문의 메모는 되살리지 않음")
        page.screenshot(path=str(SHOTS / "redispatched-stop.png"), full_page=True)

        scan_list(page, today, [again, ended, waiting], 2, again=True)
        ok(names(page)["1"] == shown, "같은 QR을 다시 읽어도 그대로")
        scan_list(page, today, [again, ended, waiting], 2)
        ok(names(page) == {"1": shown, "2": hidden, "3": "가상 주민 3"}, "반영 정보가 든 같은 갱신본을 새 QR로 받아도 옛 결과를 보고 지우지 않음")
        home(page)
        page.reload()
        unlock(page)
        expect(page.locator(".stop").first).to_be_visible()
        ok(names(page)["1"] == shown and memory_state(page)["daylist"]["stops"][0]["name"] == shown, "앱을 닫았다 열어도 그대로")
        restored = page.evaluate("""async () => {
            const C = await import('./core.js'), F = await import('./field.js'), { deriveStop } = await import('./fees.js');
            const st = F.mergeRestore(C.emptyState(), JSON.parse(JSON.stringify(C.st))), s = st.daylist.stops[0];
            return { name: s.name, outcome: deriveStop(s, st.events).outcome };
        }""")
        ok(restored == {"name": shown, "outcome": None}, "백업을 새 휴대폰에 복원해도 다시 갈 곳 그대로")

        # 새 방문의 결과를 저장: 반영 전에는 그대로, 반영이 확인되면 다시 지운다
        page.evaluate("""async ({ id, line }) => { const C = await import('./core.js'), s = C.findStop(id);
            await C.addEvent(s, 'FIELD_MEMO', { text: '가상 두 번째 메모' });
            await C.addEvent(s, 'ITEM_RESULT', { line_id: line, qty_confirmed: 2, qty_collected: 1, reason: 'NOT_PUT_OUT' });
            await C.addEvent(s, 'ATTEMPT', { outcome: 'NOT_COLLECTED' }); }""", {"id": rid(1), "line": again["items"][0]["line_id"]})
        counts = [e for e in memory_state(page)["events"] if e["kind"] == "ITEM_RESULT" and e["request_id"] == rid(1)]
        ok(counts[-1]["body"].get("counted_from") == {"qty": 1, "seq": max(e["seq"] for e in memory_state(page)["events"] if e["kind"] == "ATTEMPT" and e["request_id"] == rid(1) and e["seq"] < counts[-1]["seq"])},
           "새 방문의 수량 기록은 목록의 앞 수거분 1개와 앞 방문 다음 순번부터 셌다고 적음")
        scan_list(page, today, [again, ended, waiting], 2, released=False)
        ok(names(page)["1"] == shown, "새 결과가 아직 PC에 반영되지 않았으면 그대로")
        done = {k: v for k, v in again.items() if k != "redispatched"}
        scan_list(page, today, [done, ended, waiting], 2)
        ok(names(page) == {"1": hidden, "2": hidden, "3": "가상 주민 3"} and "가상 두 번째 메모" not in str(disk_state(page)), "새 결과의 반영이 확인되면 다시 지움")
        scan_list(page, today, [again, ended, waiting], 2)
        ok(names(page)["1"] == hidden, "그 뒤에 읽은 옛 목록의 재배차 표시로는 되살아나지 않음")
        second = next(e["event_id"][:8] for e in reversed(memory_state(page)["events"]) if e["kind"] == "ATTEMPT")
        scan_list(page, today, [{**again, "redispatched": second}, waiting], 3)
        ok(names(page)["1"] == shown, "한 번 더 다시 배차하면 다시 보임")

        # 다시 배차했다가 취소하거나 다른 날로 옮겨 목록에서 빠짐
        scan_list(page, today, [waiting], 4)
        gone = next(s for s in disk_state(page)["daylist"]["stops"] if s["request_id"] == rid(1))
        ok(gone["removed"] and gone["name"] == "" and gone["phone"] == "" and gone["lat"] is None, "목록에서 빠지면 앞 결과로 끝난 곳이므로 다시 지움")
        scan_list(page, today, [{**again, "redispatched": second}, waiting], 5)
        ok(names(page)["1"] == shown, "빠졌던 곳을 다시 배차하면 다시 보임")
        page.evaluate("async id => { const C = await import('./core.js'); await C.addEvent(C.findStop(id), 'ARRIVE', {}); }", rid(1))
        scan_list(page, today, [waiting], 6, released=False)
        ok(names(page)["1"] == shown, "빠진 곳이라도 보내지 않은 기록이 있으면 그대로")
        scan_list(page, today, [waiting], 6)
        ok(names(page)["1"] == hidden, "그 기록의 반영이 확인되면 지움")
        assert not errors, errors
    finally:
        ctx.close()


def finished_visit_is_not_saved_on_a_cleaned_phone(browser, url):
    print("\n— [오늘 자료 정리] 뒤 다시 받은 목록의 끝난 곳 —")
    ctx, page = open_mobile(browser, url)
    try:
        today, again, _, waiting = first_result(page)
        finished = visit(2, today, revisit=True, finished=True, items=[])
        empty = visit(4, today, revisit=True, items=[])
        scan_list(page, today, [finished, waiting], 1)
        ok(names(page) == {"1": "", "2": "", "3": "가상 주민 3"}, "기록이 남은 휴대폰은 끝난 곳을 지운 채로 그대로 둠")
        seed(page, {"daylist": None, "events": []})
        scan_list(page, today, [again, finished, waiting, empty], 2)
        ok(names(page) == {"1": "가상 주민 1", "3": "가상 주민 3", "4": "가상 주민 4"} and "가상 주민 2" not in str(disk_state(page)),
           "정리한 휴대폰은 끝난 곳을 저장하지 않음(다시 배차한 곳, 끝났다는 표시가 없는 곳은 받음)")
        card = page.locator(".center-card")
        expect(card).to_contain_text("3건 · 목록 갱신본 2")
        expect(card).to_contain_text("이미 끝난 1곳은 빼고 받았습니다")
        page.screenshot(path=str(SHOTS / "finished-skipped.png"))
        scan_list(page, today, [], 2, again=True)
        expect(card).to_contain_text("3건 · 목록 갱신본 2")
        ok(len(names(page)) == 3, "같은 QR을 다시 읽어도 건수는 저장된 곳 수")
        page.evaluate("async () => { (await import('./core.js')).ui.receipt = null; }")
        route(page, "#/received")
        expect(page.locator(".center-card")).to_contain_text("이미 끝난 1곳은 빼고 받았습니다")
        home(page)
        action(page, "1번 수거 이어가기")
        expect(page.locator(".stop")).to_have_count(3)
        ok([x.split()[0] for x in page.locator(".stop .seq").all_inner_texts()] == ["1", "3", "4"], "순번은 PC 순번 그대로, 수신 화면은 다시 열어도 같은 안내")
        scan_list(page, today, [finished], 3)
        expect(page.locator(".center-card")).to_contain_text("이미 끝난 1곳은 빼고 받았습니다")
        ok(names(page) == {}, "모두 끝난 목록이면 빈 목록")
    finally:
        ctx.close()


def ended_visits_do_not_keep_the_address(browser, url):
    print("\n— 끝난 곳에 전화 기록·지난 약속만 남은 경우 —")
    ctx, page = open_mobile(browser, url)
    add = """async ({ id, events }) => { const C = await import('./core.js'); for (const [kind, body] of events) await C.addEvent(C.findStop(id), kind, body); }"""
    try:
        today, again, _, waiting = first_result(page)
        line = again["items"][0]["line_id"]
        page.evaluate(add, {"id": rid(3), "events": [["CONTACT", {"result": "NO_ANSWER"}]]})
        scan_list(page, today, [again, {**waiting, "revisit": True, "finished": True, "items": []}], 2)
        expect(page.locator(".center-card")).to_contain_text("이미 끝난 1곳은 빼고 받았습니다")
        ok(names(page) == {"1": "가상 주민 1", "2": "", "3": ""} and "가상 주민 3" not in str(disk_state(page)), "전화한 기록만 있던 끝난 곳은 목록에서 빠지고 이름·주소도 지움")

        def visited(*more):
            page.evaluate(add, {"id": rid(1), "events": [["ITEM_RESULT", {"line_id": line, "qty_confirmed": 2, "qty_collected": 1, "reason": "NOT_PUT_OUT"}], ["ATTEMPT", {"outcome": "NOT_COLLECTED"}], *more]})
            return next(e["event_id"][:8] for e in reversed(memory_state(page)["events"]) if e["kind"] == "ATTEMPT")
        promise = ["REVISIT_APPT", {"date": today, "start": "15:00", "end": None}]
        mark = visited(promise)
        listed = {k: v for k, v in again.items() if k != "redispatched"}
        scan_list(page, today, [listed], 3)
        ok(names(page)["1"] == "가상 주민 1", "오늘 다시 가기로 약속했으면 결과가 반영돼도 주소를 남김")
        scan_list(page, today, [{**again, "redispatched": mark}], 4)
        visited()
        scan_list(page, today, [listed], 5)
        ok(names(page)["1"] == "", "약속대로 다시 간 새 결과가 반영되면 지난 약속 때문에 남기지 않음")
    finally:
        ctx.close()


CASES = (ended_visits_do_not_keep_the_address, release_save_failure, release_double_tap, right_code_clears_the_wrong_code_alert, share_cancel_keeps_editable,
         redispatched_visit_shows_address_again, finished_visit_is_not_saved_on_a_cleaned_phone)


def main():
    with mobile_server() as url, sync_playwright() as pw:
        browser = launch_browser(pw)
        try:
            for case in CASES:
                if not sys.argv[1:] or case.__name__ in sys.argv[1:]:
                    case(browser, url)
        finally:
            browser.close()
    print(f"\n통과 {passed()}개")


if __name__ == "__main__":
    main()
