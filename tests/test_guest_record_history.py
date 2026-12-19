"""가상 수거폰의 실제 PIN 저장소에서 초안 이어쓰기와 팀별 전달 상태를 확인한다."""
import os
from pathlib import Path
from uuid import UUID

from playwright.sync_api import expect, sync_playwright

from test_guest_list_workflow import install_camera
from test_guest_mobile_guards import guest_qr
from support.servers import PIN, mobile_server, unlock
from test_workflow_mobile import open_mobile, route, seed


def uid(n):
    return str(UUID(int=n))


def group(name, day, issue):
    return dict(ticket=f'test-ticket-{issue}', crew=name, work_date=day, issue_no=issue,
                return_key='A' * 43, entries=[], exported=0, revision=1)


def put(page, groups, dispatch=None):
    page.evaluate("""async ([groups, list]) => {
        const s = await import('./store.js');
        await s.putSecure('guestWorkJournal', groups);
        await s.putSecure('guestList', list);
    }""", [groups, dispatch])


def collection_fixture(day):
    work = group('가상 사진팀', day, 21)
    stop = dict(seq=1, address='가상 수거길 1', dong='가상동', items=[dict(name='의자', spec='', qty=2, unit='개')])
    work['entries'] = [dict(id=uid(21), kind='collection', seq=1, confirmed=[2], qty=[1],
                            additions=[], reason='한 개 남음', labels_checked=True)]
    dispatch = dict(schema='dg.guest-work/1', work_date=day, crew=work['crew'], crew_id='fixture',
                    issue_no=21, assign_ver=1, ticket=work['ticket'], return_key=work['return_key'], stops=[stop])
    return work, dispatch


def open_collection(page):
    route(page, '#/guest-list/records')
    detail = page.locator('details.record-collection')
    detail.locator('summary').click()
    return detail


def open_offline_mobile(browser, url):
    ctx = browser.new_context(viewport={'width':360, 'height':740})
    page = ctx.new_page()
    page.goto(url)
    page.get_by_placeholder('숫자 6자리 이상').fill(PIN)
    page.get_by_placeholder('한 번 더', exact=True).fill(PIN)
    page.get_by_role('button', name='PIN 설정', exact=True).click()
    expect(page.get_by_role('button', name='이 휴대폰만으로 사용')).to_be_visible()
    return ctx, page


def check_saved_photos(browser, url):
    ctx, page = open_offline_mobile(browser, url)
    try:
        work, dispatch = collection_fixture(seed(page, registered=False)['today'])
        photos = page.evaluate("""() => ['BEFORE', 'AFTER'].map((phase, i) => {
            const canvas = document.createElement('canvas');
            canvas.width = 3 + i; canvas.height = 2;
            canvas.getContext('2d').fillRect(0, 0, 2, 2);
            return {phase, jpeg:canvas.toDataURL('image/jpeg').split(',')[1]};
        })""")
        work['entries'][0]['photos'] = list(reversed(photos))
        work['exported'] = 1
        put(page, [work], dispatch)
        page.wait_for_function("() => !!navigator.serviceWorker.controller")
        ctx.set_offline(True)
        detail = open_collection(page)
        dialog = page.get_by_role('dialog', name='현장 사진 크게 보기', exact=True)
        for title, width in [('수거 전', 3), ('수거 후', 4)]:
            opener = detail.get_by_role('button', name=title+' 사진 보기', exact=True)
            expect(opener).to_be_visible(timeout=2500)
            opener.click()
            expect(dialog.get_by_role('img')).to_be_visible()
            assert dialog.locator('img').evaluate('(img) => img.naturalWidth') == width
            dialog.get_by_role('button', name='확대', exact=True).click()
            expect(dialog.get_by_role('button', name='맞춤 보기')).to_have_attribute('aria-pressed', 'true')
            dialog.get_by_role('button', name='사진 닫기', exact=True).click()
            expect(opener).to_be_focused()
        assert page.evaluate("import('./store.js').then(s => s.getSecure('guestWorkJournal'))") == [work]
        detail.get_by_role('button', name='수거 후 사진 보기').click()
        page.evaluate("import('./core.js').then(c => c.lockNow())")
        expect(page.get_by_placeholder('PIN', exact=True)).to_be_visible()
        expect(dialog).to_have_count(0)
        unlock(page)
        work['entries'][0]['photos'] = [dict(phase='AFTER', jpeg='YWJj')]
        put(page, [work], None)
        detail = open_collection(page)
        expect(detail.get_by_role('button', name='수거 전 사진 보기')).to_have_count(0)
        detail.get_by_role('button', name='수거 후 사진 보기').click()
        expect(dialog.get_by_text('사진을 불러오지 못했습니다.', exact=False)).to_be_visible()
        dialog.get_by_role('button', name='사진 닫기', exact=True).click()
        assert page.evaluate("import('./store.js').then(s => s.getSecure('guestWorkJournal'))") == [work]
        print('PASS 저장된 전·후 사진 오프라인 확대, 초점 복귀, 잠금, 손상 사진과 이전 배차 조회')
    finally:
        ctx.close()


def check_saved_edit(browser, url):
    ctx, page = open_mobile(browser, url)
    try:
        work, dispatch = collection_fixture(seed(page, registered=True)['today'])
        put(page, [work], dispatch)
        detail = open_collection(page)
        edit = detail.get_by_role('button', name='1번 수거 결과 수정', exact=True)
        expect(edit).to_be_enabled(timeout=2500)
        expect(detail).to_contain_text('첨부한 사진이 없습니다.')
        edit.click()
        reason = page.get_by_label('변동·미수거 사유')
        expect(reason).to_have_value('한 개 남음')
        reason.fill('다음 방문에 한 개 수거')
        page.get_by_role('button', name='현장 기록으로 돌아가기', exact=True).click()
        expect(detail.locator('summary')).to_be_focused()
        detail.get_by_role('button', name='1번 수거 결과 이어쓰기', exact=True).click()
        expect(reason).to_have_value('다음 방문에 한 개 수거')
        page.get_by_role('button', name='수거 결과 저장', exact=True).click()
        expect(detail.locator('summary')).to_be_focused()
        expect(detail.get_by_text('사유 · 다음 방문에 한 개 수거')).to_be_visible()
        saved = page.evaluate("import('./store.js').then(s => s.getSecure('guestWorkJournal'))")[0]
        entry = {**work['entries'][0], 'reason':'다음 방문에 한 개 수거'}
        assert saved['entries'] == [entry] and saved['draft'] is None and saved['exported'] == 0

        work.update(draft=dict(id=uid(22), kind='unload', values={'site':'가상 반입지', 'weight_kg':'7'}))
        put(page, [work], dispatch)
        detail = open_collection(page)
        expect(edit).to_be_disabled()
        expect(detail).to_contain_text('작성 중인 하차 기록')
        del work['draft']
        work['delivery'] = {'from':0, 'end':1, 'attempts':['prior']}
        put(page, [work], dispatch)
        detail = open_collection(page)
        expect(detail).to_contain_text('전달 중')
        expect(detail.get_by_role('button', name='1번 수거 결과 수정', disabled=False)).to_have_count(0)
        del work['delivery']
        for confirmed in (False, True):
            work.update(exported=1, acknowledged=[entry['id']] if confirmed else [])
            put(page, [work], dispatch)
            detail = open_collection(page)
            expect(edit).to_have_count(0)
            expect(detail).to_contain_text('접수 상세 → 현장 결과' if confirmed else '결과 가져오기 → 현장 업무 결과 확인')
        work.update(exported=0, acknowledged=[])
        put(page, [work], {**dispatch, 'ticket':'다른-발급-회차', 'issue_no':22})
        detail = open_collection(page)
        expect(edit).to_have_count(0)
        expect(detail).to_contain_text('이전 배차')
        expect(detail).to_contain_text('배차 품목 1')
        put(page, [work], dispatch)
        open_collection(page)
        edit.click()
        page.get_by_label('변동·미수거 사유').fill('배차 교체 중 작성한 초안')
        page.wait_for_function("""async () => {
            const [g] = await (await import('./store.js')).getSecure('guestWorkJournal');
            return g.draft?.values.reason === '배차 교체 중 작성한 초안';
        }""")
        page.evaluate("""async list => (await import('./store.js')).putSecure('guestList', list)""",
                      {**dispatch, 'ticket':'다른-발급-회차', 'issue_no':22})
        page.get_by_role('button', name='수거 결과 저장', exact=True).click()
        expect(page.get_by_role('alert').filter(has_text='배차가 바뀌었습니다')).to_be_visible(timeout=2500)
        kept = page.evaluate("import('./store.js').then(s => s.getSecure('guestWorkJournal'))")[0]
        assert kept['entries'] == work['entries'] and kept['draft']['values']['reason'] == '배차 교체 중 작성한 초안'
        print('PASS 상세에서 같은 수거 결과 수정·이어쓰기, 방문 복귀, 다른 초안·전달 중·PC 확인·배차 교체 보호')
    finally:
        ctx.close()


def check_record_guards(browser, url):
    ctx, page = open_mobile(browser, url)
    try:
        day = seed(page, registered=True)['today']
        first = group('가상 먼저팀', day, 10)
        first['draft'] = dict(id=uid(10), kind='unload', values={'site':'처음 반입장', 'weight_kg':'12'})
        other = group('가상 나중팀', day, 11)
        other['draft'] = dict(id=uid(11), kind='unload', values={'site':'나중 반입장', 'weight_kg':'20'})
        put(page, [first])
        route(page, '#/home')
        resume = page.get_by_role('button', name='현장 기록 이어보기', exact=True)
        expect(resume).to_be_visible()
        put(page, [other])
        resume.click()
        expect(page.get_by_role('heading', name=other['crew'], exact=True)).to_be_visible()
        expect(page.locator('form.guest-work-form')).to_have_count(0)
        page.get_by_role('button', name='하차 기록 이어쓰기', exact=True).click()
        expect(page.get_by_label('하차지', exact=True)).to_have_value('나중 반입장')

        other.update(entries=[dict(id=uid(11), kind='unload', site='저장 원본', weight_kg=5)], exported=1)
        put(page, [other])
        route(page, '#/home')
        page.get_by_role('button', name='현장 기록 보기', exact=True).click()
        page.get_by_role('button', name='하차 기록 초안 확인', exact=True).click()
        expect(page.get_by_label('하차지', exact=True)).to_be_disabled()
        expect(page.get_by_role('button', name='하차 기록 저장', exact=True)).to_be_disabled()
        expect(page.get_by_label('하차지', exact=True)).to_have_value('나중 반입장')
        page.get_by_role('button', name='현장 기록으로 돌아가기', exact=True).click()

        other.update(exported=0, delivery={'from':0, 'end':1, 'attempts':['prior']})
        other['draft']['id'] = uid(12)
        put(page, [other])
        route(page, '#/guest-list/records')
        expect(page.get_by_role('button', name='하차 기록 이어쓰기')).to_have_count(0)
        expect(page.get_by_text('결과 파일 전달 중', exact=False)).to_be_visible()
        with page.expect_download() as download:
            page.get_by_role('button', name='결과 파일 저장', exact=True).click()
        assert download.value.suggested_filename.endswith('.dgwork')
        expect(page.get_by_role('button', name='하차 기록 이어쓰기', exact=True)).to_be_visible()
        expect(page.get_by_text('PC 확인 대기 1건', exact=True)).to_be_visible()
        stored = page.evaluate("async () => (await import('./store.js')).getSecure('guestWorkJournal')")
        assert stored[0]['draft']['id'] == uid(12) and stored[0]['entries'][0]['weight_kg'] == 5

        closed = dict(ticket='closed-group', work_date=day, crew='가상 정리팀', issue_no=12, closed=True,
                      archivedCount=4, entries=[], exported=0)
        put(page, [closed])
        route(page, '#/home')
        page.get_by_role('button', name='현장 기록 보기', exact=True).click()
        expect(page.get_by_text('PC 반영 확인 후 정리한 기록 4건')).to_be_visible()
        expect(page.get_by_role('button', name='결과 파일 저장')).to_have_count(0)
        print('PASS 등록폰 QR 기록, 변경된 초안 선택 보호, 내보낸 원본 잠금, 중단한 파일 전달과 정리 이력')
    finally:
        ctx.close()


def check_offline_resume(browser, url):
    ctx, page = open_offline_mobile(browser, url)
    try:
        day = seed(page, registered=False)['yesterday']
        old = group('가상 오프라인팀', day, 4)
        old['draft'] = dict(id=uid(18), kind='unload', values={'site':'오프라인 시험장','weight_kg':'18'})
        put(page, [old])
        page.wait_for_function("() => !!navigator.serviceWorker.controller")
        ctx.set_offline(True)
        page.reload()
        unlock(page)
        page.get_by_role('button', name='현장 기록 이어보기', exact=True).click()
        expect(page.get_by_label('하차지', exact=True)).to_have_value('오프라인 시험장')
        page.get_by_label('하차 중량(kg)', exact=True).fill('19')
        page.get_by_role('button', name='← 현장 기록', exact=True).click()
        page.get_by_role('button', name='하차 기록 이어쓰기', exact=True).click()
        expect(page.get_by_label('하차 중량(kg)', exact=True)).to_have_value('19')
        page.get_by_role('button', name='하차 기록 저장', exact=True).click()
        expect(page.get_by_text('파일에 담기 전 1건', exact=True)).to_be_visible()
        route(page, '#/export')
        page.get_by_role('button', name='현장 기록 보기', exact=True).click()
        page.get_by_role('button', name='← 결과 보내기', exact=True).click()
        expect(page.get_by_role('heading', name='결과 보내기', exact=True)).to_be_visible()
        print('PASS 오프라인 재실행과 PIN 해제 후 전일 초안 복원·저장, 보내기 화면 복귀')
    finally:
        ctx.close()


def check_field_intake_access(browser, url):
    ctx, page = open_mobile(browser, url)
    button = lambda label: page.get_by_role('button', name=label, exact=True)
    try:
        dates = seed(page, registered=False)
        home = page.get_by_role('region', name='자주 쓰는 기능')
        home.get_by_role('button', name='현장 접수 추가', exact=True).click(timeout=3000)
        expect(page.get_by_label('신청인', exact=True)).to_be_visible(timeout=3500)
        expect(page.locator('video')).to_have_count(0)
        page.get_by_label('신청인', exact=True).fill('독립 접수 초안')
        button('현장 기록으로 돌아가기').click()
        button('현장 접수 이어쓰기').click()
        expect(page.get_by_label('신청인', exact=True)).to_have_value('독립 접수 초안')
        route(page, '#/guest-list')

        team = group('가상 현장팀', dates['today'], 3)
        stop = dict(seq=1, address='가상로 1', dong='가상동', items=[dict(name='의자', spec='', qty=1, unit='개')])
        work = dict(schema='dg.guest-work/1', work_date=dates['today'], crew=team['crew'], crew_id='fixture',
                    issue_no=3, assign_ver=1, ticket=team['ticket'], return_key=team['return_key'], stops=[stop])
        readonly = {k:v for k,v in work.items() if k not in ('ticket','return_key')}
        readonly['schema'] = 'dg.guest-list/1'
        install_camera(page, size=(48, 48))
        page.evaluate("frames => { window.framesToScan = frames; window.jsQR = () => framesToScan.length ? {data:framesToScan.shift()} : null; }", guest_qr(work))
        button('배차 QR 읽기').click()
        expect(button('현장 접수 추가')).to_be_in_viewport()
        assert button('현장 접수 추가').evaluate("(b) => !!(b.compareDocumentPosition(document.querySelector('.dispatch-itinerary')) & Node.DOCUMENT_POSITION_FOLLOWING)")
        button('1번 수거 결과 기록').click()
        page.get_by_label('변동·미수거 사유').fill('기존 가상 기록')
        button('배차로 돌아가기').click()
        expect(button('현장 접수 추가')).to_be_enabled()
        route(page, '#/home')
        home.get_by_role('button', name='현장 접수 추가', exact=True).click()
        expect(page.get_by_label('신청인', exact=True)).to_be_visible()
        for label, value in [('신청인','가상 접수'), ('연락처','01000001234'), ('배출 주소','가상로 2'), ('품목명','가상 의자')]:
            page.get_by_label(label, exact=True).fill(value)
        button('배차로 돌아가기').click()
        route(page, '#/home')
        button('현장 기록 이어보기').click()
        expect(button('1번 수거 결과 이어쓰기')).to_be_visible()
        team_record = page.get_by_role('region', name=f"{team['crew']} · {dates['today']} · 발급 3번", exact=True)
        team_record.get_by_role('button', name='현장 접수 이어쓰기', exact=True).click()
        expect(page.get_by_label('신청인', exact=True)).to_have_value('가상 접수')
        button('현장 접수 저장').click()
        button('1번 수거 결과 이어쓰기').click()
        expect(page.get_by_label('변동·미수거 사유')).to_have_value('기존 가상 기록')
        saved = page.evaluate("import('./store.js').then(s => s.getSecure('guestWorkJournal'))")
        assigned = next(g for g in saved if g['ticket'] == work['ticket'])
        assert len(assigned['entries']) == 1 and assigned['entries'][0]['kind'] == 'intake'
        assert assigned['draft']['kind'] == 'collection'
        assert next(g for g in saved if g.get('local_intake'))['draft']['values']['name'] == '독립 접수 초안'

        for restricted in (readonly, {**work, 'work_date':dates['yesterday'], 'entry_until':dates['today']}):
            put(page, [], restricted)
            route(page, '#/guest-list')
            button('오늘 현장 접수').click()
            expect(page.get_by_label('신청인', exact=True)).to_be_visible()
            expect(page.locator('video')).to_have_count(0)
            page.get_by_label('신청인', exact=True).fill('배차 밖 접수')
            button('현장 기록으로 돌아가기').click()
            local = page.evaluate("import('./store.js').then(s => s.getSecure('guestWorkJournal'))")
            assert len(local) == 1 and local[0]['local_intake'] and local[0]['work_date'] == dates['today']
        print('PASS 배차 없이 현장 접수·초안 복귀, 읽기 전용·전일 배차 격리, 기존 업무 QR 수거 초안 보존')
    finally:
        ctx.close()


def main():
    with mobile_server() as url, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv('CHROME') or pw.chromium.executable_path)
        ctx, page = open_mobile(browser, url)
        try:
            day = seed(page, registered=False)
            older = group('가상 가팀', day['yesterday'], 1)
            older['draft'] = dict(id=uid(1), kind='unload', values={'site':'시험 반입장', 'weight_kg':'23'})
            put(page, [older])
            route(page, '#/home')
            page.get_by_role('button', name='현장 기록 이어보기', exact=True).click()
            expect(page.get_by_label('하차지', exact=True)).to_have_value('시험 반입장', timeout=3500)
            expect(page.get_by_label('하차 중량(kg)')).to_have_value('23')
            expect(page.locator('form')).to_contain_text(day['yesterday'])
            page.get_by_label('하차 중량(kg)').fill('25')
            page.get_by_role('button', name='하차 기록 저장', exact=True).click()
            expect(page.get_by_role('heading', name='현장 기록', exact=True)).to_be_visible()
            expect(page.get_by_role('button', name='결과 파일 저장', exact=True)).to_be_visible()
            stored = page.evaluate("async () => (await import('./store.js')).getSecure('guestWorkJournal')")
            assert stored[0]['draft'] is None and stored[0]['entries'][0]['weight_kg'] == 25
            assert stored[0]['entries'][0]['id'] == uid(1)

            newer = group('가상 나팀', day['today'], 2)
            newer['entries'] = [dict(id=uid(i), kind='unload', site='가상 반입장', weight_kg=i) for i in (2, 3, 4)]
            newer.update(exported=2, acknowledged=[uid(3)], draft=dict(id=uid(5), kind='intake', values={
                'name':'가상 신청인', 'phone':'01000000000', 'address':'가상 시험로 1', 'dong':'가상동',
                'items':[{'name':'가상 의자', 'qty':'1'}]}))
            stop = {'seq':7, 'items':[{'name':'가상 의자', 'spec':'', 'qty':1, 'unit':'개'}]}
            older['draft'] = dict(id=uid(6), kind='collection', seq=7, stop=stop, values={
                'qty':['0'], 'confirmed':['1'], 'additions':[], 'reason':'가상 사유', 'photos':[]})
            repeat = group(newer['crew'], day['today'], 3)
            repeat['entries'] = [dict(id=uid(7), kind='collection', seq=7, qty=[1], confirmed=[3], labels_checked=True,
                                      additions=[dict(name='가상 선반', qty=1, collected=0)], reason='가상 확인 사유')]
            dispatch = dict(schema='dg.guest-work/1', work_date=day['today'], crew=newer['crew'], crew_id='fixture',
                            assign_ver=2, issue_no=2, ticket=newer['ticket'], return_key=newer['return_key'],
                            stops=[{**stop, 'address':'가상 새 목록 주소', 'dong':'가상동'}])
            put(page, [older, newer, repeat], dispatch)
            route(page, '#/home')
            expect(page.locator('main')).not_to_contain_text('가상 신청인')
            page.get_by_role('button', name='현장 기록 이어보기', exact=True).click()
            expect(page.locator('.guest-work-form')).to_have_count(0)
            expect(page.get_by_role('heading', name='현장 기록', exact=True)).to_be_visible()
            only_drafts = page.get_by_label('작성 중인 기록만', exact=True)
            expect(only_drafts).to_be_checked()
            expect(page.get_by_role('region', name='발급 3번', exact=False)).to_have_count(0)
            only_drafts.uncheck()
            if folder := os.getenv('DG_RECORD_QA_SHOTS'):
                expect(page.locator('.toast')).to_have_count(0, timeout=15000)
                page.evaluate("window.scrollTo(0, 0)")
                page.screenshot(path=Path(folder) / '현장기록-목록.png')
            crew = page.get_by_label('수거팀', exact=True)
            date = page.get_by_label('작업일', exact=True)
            crew.select_option(newer['crew'])
            date.select_option(day['today'])
            selected = page.get_by_role('region', name=f"{newer['crew']} · {day['today']} · 발급 2번", exact=True)
            expect(selected).to_be_visible()
            expect(selected).to_contain_text('파일에 담기 전 1건')
            expect(selected).to_contain_text('PC 확인 대기 1건')
            expect(selected).to_contain_text('PC 반영 확인 1건')
            selected.locator('details > summary').first.click()
            rows = selected.locator('.record-entries > li')
            for i, stage in enumerate(('PC 확인 대기', 'PC 반영 확인', '파일에 담기 전')):
                expect(rows.nth(i)).to_contain_text(stage)
            second_issue = page.get_by_role('region', name='발급 3번', exact=False)
            second_issue.get_by_text('저장한 기록 1건 · 전송', exact=True).click()
            second_issue.get_by_text('7번 수거 결과 · 부분 수거', exact=False).click(timeout=3500)
            expect(second_issue).to_contain_text('배차 품목 1')
            expect(second_issue).to_contain_text('현장 확인 3 · 수거 1')
            expect(second_issue).to_contain_text('가상 선반')
            expect(second_issue).to_contain_text('가상 확인 사유')
            expect(second_issue).not_to_contain_text('가상 새 목록 주소')
            expect(page.get_by_role('region', name=older['crew'], exact=False)).to_have_count(0)
            selected.get_by_role('button', name='현장 접수 이어쓰기', exact=False).click()
            expect(page.get_by_label('신청인', exact=True)).to_have_value('가상 신청인')
            page.get_by_role('button', name='현장 기록으로 돌아가기', exact=True).click()
            expect(crew).to_have_value(newer['crew'])
            expect(date).to_have_value(day['today'])
            page.set_viewport_size({'width':320, 'height':568})
            page.evaluate("document.documentElement.classList.add('fs-xl', 'text-big')")
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            if folder := os.getenv('DG_RECORD_QA_SHOTS'):
                page.evaluate("window.scrollTo(0, 0)")
                page.screenshot(path=Path(folder) / '현장기록-팀별.png')
            crew.select_option(older['crew'])
            expect(page.get_by_text('조건에 맞는 현장 기록이 없습니다.', exact=True)).to_be_visible()
            date.select_option(day['yesterday'])
            page.get_by_role('button', name='7번 수거 결과 이어쓰기', exact=False).click()
            expect(page.get_by_label('변동·미수거 사유')).to_have_value('가상 사유')
            expect(page.locator('form')).not_to_contain_text('가상 새 목록 주소')
            assert newer['ticket'] not in page.url and older['ticket'] not in page.url
            page.evaluate("import('./core.js').then(c => c.lockNow())")
            expect(page.get_by_placeholder('PIN', exact=True)).to_be_visible()
            expect(page.locator('main')).not_to_contain_text(older['crew'])
            print('PASS 홈에서 초안 직접 복원, 여러 팀·날짜·발급 회차 선택, 부분 PC 반영, 필터 복귀와 잠금')
            check_record_guards(browser, url)
            check_offline_resume(browser, url)
            check_field_intake_access(browser, url)
            check_saved_photos(browser, url)
            check_saved_edit(browser, url)
        finally:
            ctx.close()
            browser.close()


if __name__ == '__main__':
    main()
