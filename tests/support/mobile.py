"""휴대폰 화면 시험의 준비 도우미: PIN을 정한 새 휴대폰 열기, 가상 업무 상태 넣기, 가상 방문·목록·기록 만들기.

  ctx, page = open_mobile(browser, url)   # 390x844 화면, PIN 설정까지
  dates = seed(page, {"lists": [daylist(day, [stop(1, day)])]})   # 저장소에 상태를 넣고 홈으로
  route(page, "#/list")                   # 앱 라우터로 화면 이동
dgproto 는 PC 쪽 전송 규격 모듈이다(휴대폰이 받을 묶음을 시험에서 만들 때 쓴다).
모든 자료는 가상 자료다.
"""
from __future__ import annotations

import sys
from pathlib import Path

from playwright.sync_api import expect

from support.servers import PIN

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "pc"))
import dgproto  # noqa: E402,F401


def open_mobile(browser, url):
    ctx = browser.new_context(service_workers="block", viewport={"width": 390, "height": 844})
    page = ctx.new_page()
    page.goto(url)
    page.get_by_placeholder("숫자 6자리 이상").fill(PIN)
    page.get_by_placeholder("한 번 더", exact=True).fill(PIN)
    page.get_by_role("button", name="PIN 설정", exact=True).click()
    expect(page.get_by_role("button", name="이 휴대폰만으로 사용")).to_be_visible()
    page.evaluate("""async () => {
        const P = await import('./proto.js');
        const keys = await P.generateDeviceKeys(), pc = await P.generateDeviceKeys();
        window.__workflowDevice = { id: P.randomBytes(16), ...keys };
        window.__workflowPc = { pcKexPub: await P.exportRaw(pc.kex.publicKey), pcSignPub: await P.exportRaw(pc.sign.publicKey) };
    }""")
    return ctx, page


def route(page, hash_):
    page.evaluate("""async hash => {
        const C = await import('./core.js');
        if (location.hash !== hash) {
            const changed = new Promise(resolve => addEventListener('hashchange', resolve, { once: true }));
            location.hash = hash;
            await changed;
        }
        // 앱의 hashchange 처리 뒤에 시작해야 여기서 기다리는 렌더가 교체되지 않는다.
        await C.render();
    }""", hash_)


def seed(page, patch=None, registered=True):
    """PIN으로 열린 실제 저장소에 가상 업무 상태를 저장하고 앱 라우터로 그린다."""
    dates = page.evaluate("""async ({ patch, registered }) => {
        const C = await import('./core.js'), S = await import('./store.js'), F = await import('./field.js');
        if (registered) {
            await S.putRaw('device', window.__workflowDevice);
            await S.putRaw('pc', window.__workflowPc);
        } else { await S.delRaw('device'); await S.delRaw('pc'); }
        const state = { ...C.emptyState(), mode: 'PC', setupHidden: true, storagePersisted: true,
            mapEnabled: false, worker: '가상 작업자', ...patch };
        F.ensureGen(state);
        state.events = state.events.map((e, i) => ({ event_id: crypto.randomUUID(), gen: state.gen,
            seq: i + 1, ts: new Date().toISOString(), req_ver: 1, assign_ver: 1, body: {}, ...e }));
        state.seq = Math.max(state.seq, ...state.events.map(e => e.seq));
        C.setSt(state);
        C.pendingPhotos.length = 0;
        Object.assign(C.ui, { filter: 'ALL', soloView: 'TODAY', stopQ: '', dong: '', reorder: false, receipt: null });
        await C.commit();
        return { today: C.todayKST(), yesterday: C.todayKST(-1), tomorrow: C.todayKST(1) };
    }""", {"patch": patch or {}, "registered": registered})
    route(page, "#/home")
    return dates


def stop(number, date, **extra):
    return {"request_id": f"workflow-{number}", "receipt_no": f"가상-{number}", "seq": number,
            "req_ver": 1, "assign_ver": 1, "status": "ASSIGNED", "planned_date": date,
            "name": f"가상 주민 {number}", "phone": "01000000000", "address": f"가상시 가상동 시험길 {number}",
            "dong": "가상동", "items": [{"line_id": f"line-{number}", "name": "가상 의자", "spec": "시험용",
            "unit": "EA", "unit_label": "개", "qty": 1, "price_status": "CONFIRMED", "unit_price": 1000,
            "amount": 1000}], **extra}


def daylist(date, stops):
    return {"work_date": date, "crew": "가상 수거팀", "assign_ver": 1, "stops": stops}


def event(number, kind="ATTEMPT", **body):
    return {"request_id": f"workflow-{number}", "kind": kind, "body": body or {"outcome": "PARTIAL"}}


def action(page, label):
    card = page.locator(".next-action")
    expect(card).to_have_count(1, timeout=2000)
    expect(card.get_by_role("heading", name="지금 할 일", exact=True)).to_be_visible()
    expect(card.get_by_role("button")).to_have_count(1)
    expect(card.get_by_role("button", name=label, exact=True)).to_be_visible()
    return card.get_by_role("button", name=label, exact=True)


def go_home(page):
    page.evaluate("async () => { location.hash = '#/home'; await (await import('./core.js')).render(); }")
