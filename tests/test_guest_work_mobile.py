"""등록 자료가 없는 휴대폰에서 세 종류의 기록을 남기고 PC용 파일을 복호화한다."""
import base64
import json
import os
import tempfile
from datetime import datetime
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from playwright.sync_api import expect, sync_playwright

from guest_pickup_checks import check_pickup_items
from support.servers import PIN, mobile_server
from test_workflow_mobile import open_mobile, route, seed


def store_guest(page, dispatch, groups):
    page.evaluate("""async ([list, groups]) => {
        const store = await import('./store.js');
        await store.putSecure('guestList', list);
        await store.putSecure('guestWorkJournal', groups);
    }""", [dispatch, groups])


def check_home_map(page, during_save=None):
    page.get_by_role('button', name='지도', exact=True).click()
    expect(page.get_by_role('heading', name='가상 새 팀')).to_be_visible()
    expect(page.locator('.pin')).to_have_count(2, timeout=30000)
    expect(page.locator('.pin.focus')).to_have_attribute('aria-label', '2번 수거지 · 다음 수거지')
    expect(page.get_by_text('시험길 3', exact=False)).to_be_visible()
    expect(page.locator('main')).not_to_contain_text('가상 다른 팀')
    page.locator('.pin.focus').click()
    expect(page.get_by_role('heading', name='2번 · 시험길 2')).to_be_focused()
    page.get_by_role('button', name='2번 수거 결과 기록').click()
    page.get_by_role('button', name='모두 수거', exact=True).click()
    page.get_by_label('실물 배출표 확인', exact=False).check()
    if during_save:
        # 초안을 쓴 뒤 결과 저장이 배차 원본을 대조하는 순간에만 멈춘다.
        page.evaluate("""async () => {
            await (await import('./core.js')).flushSteps();
            const subtle = crypto.subtle, decrypt = subtle.decrypt.bind(subtle);
            const gate = new Promise(resolve => { window.releaseVisit = resolve; });
            window.readingVisit = false;
            subtle.decrypt = async (...args) => {
                if (new TextDecoder().decode(args[0].additionalData) === 'guestList') {
                    delete subtle.decrypt;
                    window.readingVisit = true;
                    await gate;
                }
                return decrypt(...args);
            };
        }""")
    page.get_by_role('button', name='수거 결과 저장').click()
    if during_save:
        page.wait_for_function('() => window.readingVisit === true')
        page.evaluate("""async action => {
            const S = await import('./store.js');
            if (action === 'change') {
                const list = await S.getSecure('guestList');
                await S.putSecure('guestList', {...list, issue_no:10, ticket:'replacement', crew:'가상 교체 팀'});
            } else if (action === 'journal') {
                const groups = await S.getSecure('guestWorkJournal');
                const group = groups.find(g => g.ticket === 'current-ticket');
                group.entries.push({...group.entries[0], id:crypto.randomUUID(), seq:3});
                group.revision++;
                await S.putSecure('guestWorkJournal', groups);
            } else if (action === 'lock') {
                const locking = (await import('./core.js')).lockNow();
                window.releaseVisit();
                return locking;
            } else {
                const moved = new Promise(done => addEventListener('hashchange', done, {once:true}));
                history.back();
                await moved;
            }
            window.releaseVisit();
        }""", during_save)
        if during_save == 'change':
            expect(page.get_by_text('배차가 바뀌었습니다.', exact=False)).to_be_visible()
            expect(page.get_by_role('button', name='수거 결과 저장')).to_be_disabled()
        elif during_save == 'journal':
            expect(page.get_by_text('다른 창에서 기록이 바뀌었습니다.', exact=False)).to_be_visible()
        elif during_save == 'lock':
            page.get_by_label('PIN', exact=True).fill(PIN)
            page.get_by_role('button', name='잠금 해제', exact=True).click()
            expect(page.get_by_label('PIN', exact=True)).to_have_count(0)
            route(page, '#/map')
        else:
            expect(page.get_by_role('heading', name='배차 지도')).to_be_visible()
        state = page.evaluate("""async () => {
            const S = await import('./store.js');
            const group = (await S.getSecure('guestWorkJournal')).find(g => g.ticket === 'current-ticket');
            return [(await S.getSecure('guestList')).issue_no, group.entries.map(e=>e.seq), group.draft?.seq ?? null];
        }""")
        if during_save == 'change':
            assert state == [10, [1], 2], '새 배차와 작성 중 초안을 보존하고 옛 결과 확정을 막는다.'
            page.get_by_role('button', name='배차로 돌아가기', exact=True).click()
            expect(page.get_by_role('heading', name='가상 교체 팀')).to_be_visible()
            return
        if during_save == 'journal':
            assert state == [9, [1, 3], 2], '저장 중 바뀐 기록과 초안을 덮어쓰지 않는다.'
            return
        assert state == [9, [1, 2], None], '뒤로 가거나 잠가도 저장을 끝내고 2번 초안만 지운다.'
    else:
        route(page, '#/map')
    expect(page.get_by_text('다음 수거지 · 3번', exact=False)).to_be_visible()
    expect(page.locator('.pin.focus')).to_have_count(0)
    page.get_by_text('3번 · 시험길 3', exact=True).click()
    expect(page.get_by_role('heading', name='3번 · 시험길 3')).to_be_focused()


def check_send_tab(page, day):
    page.get_by_role('link', name='보내기', exact=True).click()
    here = page.get_by_role('region', name='가상 새 팀', exact=False)
    old = page.get_by_role('region', name='가상 다른 팀', exact=False)
    expect(here).to_contain_text(day)
    expect(here).to_contain_text('저장 1건 · 파일에 담은 기록 0건 · PC 반영 확인 0건')
    save = here.get_by_role('button', name='결과 파일 저장', exact=True)
    expect(save).to_be_in_viewport()
    with page.expect_download() as received:
        save.click()
    assert received.value.suggested_filename.endswith('.dgwork')
    expect(here).to_contain_text('파일에 담은 기록 1건 · PC 반영 확인 0건')
    expect(old).to_contain_text('파일에 담은 기록 0건 · PC 반영 확인 0건')
    here.get_by_role('button', name='PC 반영 확인 QR 읽기').click()
    expect(page.get_by_role('heading', name='PC 반영 확인 QR 읽기')).to_be_visible()
    page.get_by_role('button', name='보내기로 돌아가기').click()
    expect(here.get_by_role('button', name='PC 반영 확인 QR 읽기')).to_be_visible()


def guest_views(browser, url):
    ctx, page = open_mobile(browser, url)
    try:
        dates = seed(page, {'mapEnabled': True}, registered=False)
        day = dates['today']
        key = base64.urlsafe_b64encode(AESGCM.generate_key(bit_length=256)).decode().rstrip('=')
        item = dict(name='의자', spec='', qty=1, unit='개')
        work = dict(schema='dg.guest-work/3', work_date=day, crew='가상 새 팀', crew_id='current',
                    assign_ver=2, issue_no=9, ticket='current-ticket', return_key=key,
                    stops=[dict(seq=i, dong='시험동', address=f'시험길 {i}', items=[item]) for i in (1, 2, 3)],
                    route=[dict(kind='stop', seq=1, point=[35.15, 126.92]),
                           dict(kind='stop', seq=2, point=[35.151, 126.921]), dict(kind='stop', seq=3)])
        def journal(crew, ticket, issue, seq):
            entry = dict(kind='collection', id='8fce2280-adf0-4ac9-bc6d-b91f018c9f72', seq=seq,
                         qty=[1], confirmed=[1], labels_checked=True, reason='', additions=[])
            return dict(ticket=ticket, return_key=key, work_date=day, crew=crew, issue_no=issue,
                        exported=0, revision=1, entries=[entry])
        groups = [journal('가상 다른 팀','older-ticket',7,2), journal(work['crew'],work['ticket'],work['issue_no'],1)]
        page.route('https://tiles.openfreemap.org/**', lambda tile: tile.abort())
        for during_save in (None, 'back', 'lock', 'journal', 'change'):
            store_guest(page, work, groups)
            route(page, '#/home')
            check_home_map(page, during_save)

        yesterday = {**work, 'work_date': dates['yesterday']}
        store_guest(page, {**yesterday, 'entry_until': day}, groups)
        route(page, '#/map')
        expect(page.get_by_text('전일 수거 결과 입력', exact=False)).to_be_visible()
        expect(page.get_by_role('button', name='다음 수거지', exact=False)).to_have_count(0)
        store_guest(page, yesterday, groups)
        route(page, '#/map')
        expect(page.locator('main')).not_to_contain_text('시험길')
        assert page.evaluate("async ()=>(await import('./store.js')).getSecure('guestList')") is None

        readonly = {k:work[k] for k in ('work_date','crew_id','assign_ver','issue_no','stops')}
        readonly.update(schema='dg.guest-list/1', crew='가상 조회팀')
        store_guest(page, readonly, groups)
        route(page, '#/map')
        expect(page.get_by_role('heading', name='가상 조회팀')).to_be_visible()
        expect(page.get_by_text('조회 전용', exact=False)).to_be_visible()
        expect(page.get_by_role('heading', name='위치 미지정 3건')).to_be_visible()
        expect(page.locator('.pin')).to_have_count(0)
        page.get_by_role('button', name='3번 · 시험길 3', exact=True).click()
        expect(page.get_by_role('heading', name='3번 · 시험길 3')).to_be_focused()
        expect(page.get_by_role('list', name='방문 순서').get_by_role('button', name='수거 결과', exact=False)).to_have_count(0)
        expect(page.get_by_role('button', name='현장 접수 추가')).to_have_count(0)

        store_guest(page, work, groups)
        route(page, '#/home')
        check_send_tab(page, day)
        store_guest(page, work, [])
        route(page, '#/export')
        here = page.get_by_role('region', name='가상 새 팀', exact=False)
        expect(here).to_contain_text('저장 0건 · 파일에 담은 기록 0건 · PC 반영 확인 0건')
        expect(here.get_by_role('button', name='결과 파일 저장')).to_have_count(0)
        partial = {**groups[1], 'archivedCount':2, 'archivedStops':[2,3]}
        store_guest(page, work, [partial])
        route(page, '#/export')
        expect(here).to_contain_text('현재 보관 중 · 저장 1건 · 파일에 담은 기록 0건 · PC 반영 확인 0건')
        expect(here).to_contain_text('PC 반영 확인 후 정리한 기록 2건')
        expect(here.get_by_role('button', name='결과 파일 저장')).to_be_visible()
    finally:
        ctx.close()


def main():
    with mobile_server() as url, sync_playwright() as pw, tempfile.TemporaryDirectory() as tmp:
        browser = pw.chromium.launch(executable_path=os.getenv('CHROME') or pw.chromium.executable_path)
        guest_views(browser, url)
        check_pickup_items(browser, url, Path(tmp))
        ctx, page = open_mobile(browser, url)
        try:
            seed(page, {}, registered=False)
            today = page.evaluate("async () => (await import('./core.js')).todayKST()")
            key = AESGCM.generate_key(bit_length=256)
            work = dict(schema='dg.guest-work/1', work_date=today, crew='가상팀', crew_id='mock',
                        assign_ver=1, issue_no=71, ticket='synthetic-ticket', return_key=base64.urlsafe_b64encode(key).decode().rstrip('='),
                        stops=[dict(seq=1,dong='시험동',address='시험길 1',items=[dict(name='의자',spec='',qty=2,unit='개')])])
            page.evaluate("async x=>(await import('./store.js')).putSecure('guestList', x)",work)
            route(page, '#/guest-list')
            page.get_by_role('button',name='1번 수거 결과 기록').click(timeout=3000)
            form = page.locator('.guest-work-form')
            save = form.get_by_role('button', name='수거 결과 저장')
            expect(form.get_by_text('시험길 1', exact=True)).to_be_visible()
            for width, height in ((320, 568), (390, 740)):
                page.set_viewport_size({'width': width, 'height': height})
                box = save.bounding_box()
                assert box and 0 <= box['y'] and box['y'] + box['height'] <= height, '첫 화면에 저장 버튼 표시'
                assert form.evaluate("() => document.documentElement.scrollWidth <= innerWidth")
            counts = form.get_by_role('status', name='현장 수거 수량')
            expect(counts).to_contain_text('0 / 2')
            save.click()
            expect(form.get_by_label('변동·미수거 사유')).to_be_focused()
            expect(form.get_by_role('alert')).to_be_in_viewport()
            page.get_by_label('의자 수거 수량').fill('1')
            expect(counts).to_contain_text('1 / 2')
            page.get_by_role('checkbox',name='실물 배출표 확인 · 이번 수거 1장').check()
            page.get_by_label('의자 수거 수량').fill('2')
            expect(page.get_by_role('checkbox',name='실물 배출표 확인 · 이번 수거 2장')).not_to_be_checked()
            page.get_by_label('의자 수거 수량').fill('1')
            page.get_by_label('변동·미수거 사유').fill('1개 미배출')
            page.get_by_role('button',name='수거 결과 저장').click()
            itinerary = page.get_by_role('list', name='방문 순서')
            expect(itinerary.get_by_text('부분 수거 · 배출표 확인 대기',exact=True)).to_be_visible()
            expect(itinerary.get_by_role('heading',name='1번 · 시험길 1')).to_be_focused()
            expect(page.get_by_text('기록 1곳 · 미기록 0곳',exact=True)).to_be_visible()
            page.get_by_role('button',name='현장 접수 추가').click()
            for label,value in [('신청인','가상 신청인'),('연락처','01000001234'),('배출 주소','시험로 9'),('행정동','시험동'),('품목명','책상')]:
                page.get_by_label(label,exact=True).fill(value)
            page.get_by_role('button',name='현장 접수 저장').click()
            page.get_by_role('button',name='하차 기록 추가').click()
            page.get_by_label('하차지').fill('가상 반입지')
            page.get_by_role('button',name='배차로 돌아가기').click()
            page.get_by_role('button',name='입력 중인 하차 기록 이어쓰기').click()
            expect(page.get_by_label('하차지')).to_have_value('가상 반입지')
            page.get_by_label('하차 중량(kg)').fill('17.5')
            page.get_by_role('button',name='하차 기록 저장').click()
            page.get_by_role('button',name='하차 기록 수정').click(timeout=3000)
            page.get_by_label('하차 중량(kg)').fill('18.5')
            page.get_by_role('button',name='하차 기록 저장').click()
            expect(page.get_by_text('기록 1곳 · 미기록 0곳',exact=True)).to_be_visible()
            # 목록 삭제·만료와 별개로 저장한 기록을 다시 열고 파일로 전달할 수 있다.
            page.evaluate("async ()=>(await import('./store.js')).putSecure('guestList',null)")
            route(page, '#/home')
            route(page, '#/guest-list')
            page.evaluate("""() => {
                navigator.canShare=()=>true;
                navigator.share=async()=>{throw new DOMException('cancel','AbortError')};
            }""")
            route(page, '#/guest-list')
            page.get_by_role('button',name='결과 파일 공유').click()
            expect(page.get_by_text('공유를 취소했습니다.',exact=False)).to_be_visible()
            route(page, '#/guest-list')
            expect(page.get_by_role('button',name='하차 기록 수정')).to_be_visible(timeout=2000)
            expect(page.get_by_role('button',name='반영한 기록 정리')).to_have_count(0)
            page.evaluate("() => { navigator.share=async()=>{throw new DOMException('gesture','NotAllowedError')}; }")
            page.get_by_role('button',name='결과 파일 공유').click()
            expect(page.get_by_text('[결과 파일 저장]을 사용하세요.',exact=False)).to_be_visible()
            # 공유를 기다리는 사이 파일 저장이 성공한 후의 취소는 그 성공을 되돌리지 않는다.
            page.evaluate("""() => { navigator.share=()=>new Promise((_,reject)=>{
                window.cancelGuestShare=()=>reject(new DOMException('cancel','AbortError'));
                document.body.dataset.guestShare='waiting';
            }); }""")
            page.get_by_role('button',name='결과 파일 공유').click()
            expect(page.locator('body')).to_have_attribute('data-guest-share','waiting')
            with page.expect_download() as download:
                page.get_by_role('button',name='결과 파일 저장').click()
            page.evaluate("window.cancelGuestShare()")
            file = download.value
            assert file.suggested_filename.endswith('.dgwork')
            dest = Path(tmp)/'out.dgwork'
            file.save_as(dest)
            pack = json.loads(dest.read_text('utf-8'))
            decode = lambda s: base64.urlsafe_b64decode(s + '=' * (-len(s)%4))
            records = json.loads(AESGCM(key).decrypt(decode(pack['iv']),decode(pack['ciphertext']),work['ticket'].encode()))['entries']
            assert [r['kind'] for r in records]==['collection','intake','unload']
            assert records[0]['qty']==[1] and records[1]['name']=='가상 신청인' and records[2]['weight_kg']==18.5
            assert len({r['id'] for r in records})==3
            expect(page.get_by_role('button',name='하차 기록 수정')).to_have_count(0)
            with page.expect_download() as retransmit:
                page.get_by_role('button',name='결과 파일 저장').click()
            retransmit.value.save_as(dest)
            repeat=json.loads(dest.read_text('utf8'))
            assert json.loads(AESGCM(key).decrypt(decode(repeat['iv']),decode(repeat['ciphertext']),work['ticket'].encode()))['entries']==records
            expect(page.get_by_role('button',name='반영한 기록 정리')).to_have_count(0)
            expect(page.get_by_role('button',name='PC 반영 확인 QR 읽기')).to_be_visible()
            expect(page.get_by_role('button',name='결과 파일 저장')).to_be_visible()
            assert page.evaluate("async () => !(await (await import('./store.js')).getRaw('device'))")
            # 이미 그려 둔 화면에서 보관 기록이 외부 정리된 상태를 재현한다.
            page.evaluate("""async () => {
                const S=await import('./store.js'), groups=await S.getSecure('guestWorkJournal');
                Object.assign(groups[0], {closed:true,entries:[],exported:0,revision:groups[0].revision+1});
                delete groups[0].return_key;
                await S.putSecure('guestWorkJournal',groups);
            }""")
            page.get_by_role('button',name='결과 파일 저장').click()
            expect(page.get_by_text('다른 창에서 현장 기록이 바뀌었습니다.',exact=False)).to_be_visible(timeout=3000)
            replacement = {**work, 'ticket':'synthetic-second-ticket', 'issue_no':72}
            page.evaluate("async x=>(await import('./store.js')).putSecure('guestList', x)",replacement)
            route(page,'#/guest-list')
            page.get_by_role('button',name='하차 기록 추가').click()
            # 바로 잠가도 마지막 입력을 저장하고 다음날에는 현재 목록 없이 초안만 복원한다.
            page.get_by_label('하차지').fill('야간 반입지')
            page.evaluate("async ()=>(await import('./core.js')).lockNow()")
            tomorrow = page.evaluate("async ()=>(await import('./core.js')).todayKST(1)")
            page.clock.set_fixed_time(datetime.fromisoformat(tomorrow+'T08:00:00+09:00'))
            page.get_by_label('PIN',exact=True).fill(PIN)
            page.get_by_role('button',name='잠금 해제',exact=True).click()
            expect(page.get_by_label('PIN',exact=True)).to_have_count(0)
            route(page,'#/guest-list')
            expect(page.get_by_role('button',name='1번 수거 결과 기록')).to_have_count(0)
            page.get_by_role('button',name='입력 중인 하차 기록 이어쓰기').click()
            expect(page.get_by_label('하차지')).to_have_value('야간 반입지')
            page.get_by_label('하차 중량(kg)').fill('20')
            page.get_by_role('button',name='하차 기록 저장').click()
            expect(page.get_by_role('button',name='결과 파일 저장')).to_have_count(1)
            page.evaluate("() => { navigator.share=async()=>{}; }")
            page.get_by_role('button',name='결과 파일 공유').click()
            expect(page.get_by_role('button',name='반영한 기록 정리')).to_have_count(0)
            expect(page.get_by_role('button',name='PC 반영 확인 QR 읽기')).to_be_visible()
            print('기기 등록 없이 부분 수거·접수·하차 저장, 목록 교체 뒤 암호화 결과 파일 내보내기 통과')
        finally:
            ctx.close()
            browser.close()


if __name__=='__main__':
    main()
